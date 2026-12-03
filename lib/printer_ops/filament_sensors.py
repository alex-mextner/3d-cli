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
    global_path: bool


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
    settings = {name.casefold(): value for name, value in sensor_settings(raw).items()}
    # The config keys are lowercased by Klipper; live object names preserve case.
    names = {name.casefold(): name for name in raw if name.startswith(SENSOR_PREFIXES)}
    for name in settings:
        if name.startswith(SENSOR_PREFIXES):
            names.setdefault(name, name)
    single_head = len(known_extruders(raw)) <= 1
    out = []
    for name in sorted(names.values()):
        state = raw.get(name)
        state = state if isinstance(state, dict) else {}
        cfg = settings.get(name.casefold())
        cfg = cfg if isinstance(cfg, dict) else {}
        extruder = cfg.get("extruder")
        out.append(Sensor(
            name, _boolean(state.get("filament_detected")), _boolean(state.get("enabled")),
            extruder if isinstance(extruder, str) and extruder else None,
            name.startswith("filament_switch_sensor ") or _analog_presence(cfg),
            single_head and not extruder,
        ))
    return out


def known_extruders(raw: dict[str, Any]) -> set[str]:
    settings = sensor_settings(raw)
    names = raw.keys() | settings.keys()
    known = {name for name in names if name == "extruder" or (name.startswith("extruder") and name[8:].isdigit())}
    for cfg in settings.values():
        head = cfg.get("extruder") if isinstance(cfg, dict) else None
        if isinstance(head, str) and head:
            known.add(head)
    return known


def active_extruder(raw: dict[str, Any]) -> str | None:
    toolhead = raw.get("toolhead")
    active = toolhead.get("extruder") if isinstance(toolhead, dict) else None
    if isinstance(active, str) and active:
        return active
    # Old single-head payloads may omit toolhead. Never guess across several heads.
    known = known_extruders(raw)
    return next(iter(known)) if len(known) == 1 else None


def relevant(sensor: Sensor, extruders: set[str]) -> bool:
    # An unbound switch is a common path only on a single-head printer. Do not
    # guess which independent lane an unbound switch belongs to on a toolchanger.
    return sensor.global_path or sensor.extruder in extruders


def runtime_path_ready(raw: dict[str, Any], sensor: Sensor) -> bool:
    """A toolchanger's idle active head is not necessarily the job's first head.

    Preflight checks the G-code's used tools. Runtime selects the active head only
    after extrusion begins; the initial macro may select a different one first.
    Single-head shared switches remain actionable on the first printing frame.
    """
    if sensor.extruder is None or len(known_extruders(raw)) <= 1:
        return True
    stats = raw.get("print_stats")
    used = stats.get("filament_used") if isinstance(stats, dict) else None
    return isinstance(used, (int, float)) and not isinstance(used, bool) and math.isfinite(used) and used > 0


def current_presence(raw: dict[str, Any], name: str, *, detected: bool) -> bool:
    active = active_extruder(raw)
    return any(
        sensor.name == name and sensor.presence and sensor.enabled is True
        and sensor.detected is detected and relevant(sensor, {active} if active else set())
        and (detected or runtime_path_ready(raw, sensor))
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
    selected = [sensor for sensor in sensors(raw) if relevant(sensor, required) or sensor.extruder is None]
    if not selected:
        return [("filament sensors", "SKIP", "no relevant physical filament sensors reported; presence is unverified")]
    out = []
    for sensor in selected:
        label = f"filament sensor {sensor.name.split(' ', 1)[1]}"
        if sensor.extruder is None and not sensor.global_path:
            outcome, detail = "SKIP", "sensor-to-head association is unknown; physical protection is unverified"
        elif not sensor.presence:
            outcome, detail = "SKIP", "motion encoder: static filament presence is unverified before extrusion"
        elif sensor.enabled is False:
            outcome, detail = "FAIL", "sensor is disabled; filament protection is unverified"
        elif sensor.enabled is not True:
            outcome, detail = "FAIL", "sensor enable state is unavailable; filament protection is unverified"
        elif sensor.detected is False:
            outcome, detail = "FAIL", "physical sensor reports no filament; load the required path before starting"
        elif sensor.detected is not True:
            outcome, detail = "FAIL", "physical filament reading is unavailable"
        else:
            outcome, detail = "PASS", "physical sensor reports filament present"
        out.append((label, outcome, f"{sensor.name}: {detail}"))
    return out


def require_filament(adapter: Adapter, status: PrinterStatus, used_tools: list[int], *,
                     approved_failures: frozenset[tuple[str, str]] = frozenset()) -> None:
    """A fresh final check immediately before the native start request."""
    checked = with_filament_status(adapter, status)
    failures = [detail for name, outcome, detail in check_filament(checked.raw, used_tools)
                if outcome == "FAIL" and (name, detail) not in approved_failures]
    if failures:
        raise PrinterRefused("filament check failed; start refused: " + "; ".join(failures), command="printer")
