"""Physical filament evidence, separate from spool inventory and RFID metadata.

Klipper switches report presence. Ordinary motion encoders cannot prove static
presence before extrusion. Snapmaker's analog motion-sensor variant exposes
``analog_range`` and reports filtered presence; its configured ``extruder`` binds
it to a head. Runtime selects the active extruder; preflight selects G-code tools.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from printer_ops.base import Adapter, PrinterRefused, PrinterStatus

SENSOR_PREFIXES = ("filament_switch_sensor ", "filament_motion_sensor ")


@dataclass(frozen=True)
class Sensor:
    name: str
    detected: bool | None
    enabled: bool | None
    extruder: str | None
    presence: bool


def _boolean(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _analog_presence(settings: dict[str, Any]) -> bool:
    value = settings.get("analog_range")
    return (
        isinstance(value, (list, tuple)) and len(value) == 2
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in value)
        and value[0] < value[1]
    )


def sensor_settings(raw: dict[str, Any]) -> dict[str, Any]:
    config = raw.get("configfile")
    settings = config.get("settings") if isinstance(config, dict) else None
    return settings if isinstance(settings, dict) else {}


def sensors(raw: dict[str, Any]) -> list[Sensor]:
    settings = sensor_settings(raw)
    names = sorted(name for name in raw.keys() | settings.keys() if name.startswith(SENSOR_PREFIXES))
    out = []
    for name in names:
        state = raw.get(name)
        state = state if isinstance(state, dict) else {}
        cfg = settings.get(name)
        cfg = cfg if isinstance(cfg, dict) else {}
        extruder = cfg.get("extruder")
        out.append(Sensor(
            name, _boolean(state.get("filament_detected")), _boolean(state.get("enabled")),
            extruder if isinstance(extruder, str) and extruder else None,
            name.startswith("filament_switch_sensor ") or _analog_presence(cfg),
        ))
    return out


def active_extruder(raw: dict[str, Any]) -> str | None:
    toolhead = raw.get("toolhead")
    active = toolhead.get("extruder") if isinstance(toolhead, dict) else None
    if isinstance(active, str) and active:
        return active
    # Old single-head payloads may omit toolhead. Never guess across several heads.
    configured = {sensor.extruder for sensor in sensors(raw) if sensor.extruder is not None}
    heaters = {name for name in raw if name == "extruder" or (name.startswith("extruder") and name[8:].isdigit())}
    known = configured | heaters
    return next(iter(known)) if len(known) == 1 else None


def relevant(sensor: Sensor, extruders: set[str]) -> bool:
    # Unbound switches monitor a shared path (e.g. the two K1 switches).
    return sensor.extruder is None or sensor.extruder in extruders


def current_presence(raw: dict[str, Any], name: str, *, detected: bool) -> bool:
    active = active_extruder(raw)
    return any(
        sensor.name == name and sensor.presence and sensor.enabled is True
        and sensor.detected is detected and relevant(sensor, {active} if active else set())
        for sensor in sensors(raw)
    )


def current_absence(raw: dict[str, Any], name: str) -> bool:
    return current_presence(raw, name, detected=False)


def with_filament_status(adapter: Adapter, status: PrinterStatus) -> PrinterStatus:
    """Read live sensor/config fields only for safety checks, not every status poll."""
    raw = adapter.filament_status()
    return replace(status, raw={**status.raw, **raw}) if raw is not None else status


def check_filament(raw: dict[str, Any], used_tools: list[int]) -> list[tuple[str, str, str]]:
    """(name, outcome, detail); absence/disabled/unreadable relevant presence fails."""
    required = {"extruder" if i == 0 else f"extruder{i}" for i in (used_tools or [0])}
    selected = [sensor for sensor in sensors(raw) if relevant(sensor, required)]
    if not selected:
        return [("filament sensors", "SKIP", "no relevant physical filament sensors reported; presence is unverified")]
    out = []
    for sensor in selected:
        label = f"filament sensor {sensor.name.split(' ', 1)[1]}"
        if not sensor.presence:
            outcome, detail = "SKIP", "motion encoder: static filament presence is unverified before extrusion"
        elif sensor.enabled is not True:
            outcome, detail = "FAIL", "sensor disabled or enable state unreadable; filament protection is unverified"
        elif sensor.detected is False:
            outcome, detail = "FAIL", "physical sensor reports no filament; load the required path before starting"
        elif sensor.detected is not True:
            outcome, detail = "FAIL", "physical filament reading is unavailable"
        else:
            outcome, detail = "PASS", "physical sensor reports filament present"
        out.append((label, outcome, f"{sensor.name}: {detail}"))
    return out


def require_filament(adapter: Adapter, status: PrinterStatus, used_tools: list[int]) -> None:
    """A fresh final check immediately before the native start request."""
    checked = with_filament_status(adapter, status)
    failures = [detail for _, outcome, detail in check_filament(checked.raw, used_tools) if outcome == "FAIL"]
    if failures:
        raise PrinterRefused("filament check failed; start refused: " + "; ".join(failures), command="printer")
