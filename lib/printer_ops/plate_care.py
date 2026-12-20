"""Explicit mounted-plate care, separate from adhesive application.

A recent owner report is not an exact wash timestamp. Counts since that report
are lower bounds, useful for reminders, never proof that a plate is clean/dirty.
No network writes, printer commands, automatic washing records or start gates.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

from errors import UsageError
from printer_ops import glue


def config_path() -> Path:
    from cli.paths import config_dir

    return config_dir() / "plate-care.json"


def state_path(printer: str) -> Path:
    from cli.paths import state_dir

    return state_dir() / "plate-care" / f"{glue._check_name(printer)}.json"


def policy(printer: str) -> dict[str, Any] | None:
    value = glue._read_json(config_path()).get(printer)
    if not isinstance(value, dict) or value.get("enabled") is not True:
        return None
    if not value.get("plate_id") or not value.get("plate_type"):
        raise UsageError("plate-care policy needs plate_id and plate_type")
    for key, default in [("max_prints", 5), ("max_days", 7)]:
        number = value.get(key, default)
        if (
            isinstance(number, bool)
            or not isinstance(number, (int, float))
            or not math.isfinite(number)
            or not 0 < number <= 3650
        ):
            raise UsageError(f"plate-care {key} must be positive and at most 3650")
    return value


def scope_matches(p: dict[str, Any], gcode: Path | str | None) -> bool:
    if gcode is None:
        return True  # Telegram maintenance note; no material-safety assertion.
    with Path(gcode).open("rb") as stream:
        stream.seek(0, 2)
        stream.seek(max(0, stream.tell() - 512 * 1024))
        text = stream.read().decode("utf-8", errors="replace")
    cfg = {}
    for line in text.splitlines():
        if line.startswith("; ") and " = " in line:
            key, value = line[2:].split(" = ", 1)
            cfg[key] = value.strip()
    if cfg.get("curr_bed_type") != p["plate_type"]:
        return False
    materials = [m.strip().upper() for m in cfg.get("filament_type", "").split(";")]
    try:
        grams = [float(x) for x in cfg.get("filament used [g]", "").split(",")]
    except ValueError:
        grams = []
    if len(grams) == len(materials) and any(g > 0 for g in grams):
        materials = [m for m, g in zip(materials, grams, strict=True) if g > 0]
    allowed = {str(m).upper() for m in p.get("no_glue_materials", [])}
    return bool(materials) and all(m in allowed for m in materials)


def handles(printer: str, gcode: Path | str | None = None) -> bool:
    p = policy(printer)
    return p is not None and scope_matches(p, gcode)


def record(
    printer: str,
    *,
    at: float | None = None,
    recent: bool = False,
    note: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    path = state_path(printer)
    p = policy(printer)
    if p is None:
        raise UsageError(f"no plate-care policy configured for {printer}")
    now = time.time() if now is None else now
    actual = now if at is None else at
    if not math.isfinite(actual) or actual > now + 300:
        raise UsageError("washing date must be finite and not in the future")
    previous = glue._read_json(path)
    event = {
        "plate_id": p["plate_id"],
        "washed_at": None if recent else glue._iso(actual),
        "reported_at": glue._iso(now),
        "timing": "owner_report_recent_exact_time_unknown"
        if recent
        else "owner_confirmed_exact",
        "note": note,
        "provenance": "owner_report",
    }
    event["previous_records"] = [
        *previous.get("previous_records", []),
        *(
            [{k: v for k, v in previous.items() if k != "previous_records"}]
            if previous
            else []
        ),
    ][-20:]
    glue._write_json(path, event)
    return event


def evaluate(
    printer: str,
    *,
    history_for: glue.HistoryFor = glue.moonraker_history,
    now: float | None = None,
) -> dict[str, Any]:
    p = policy(printer)
    if p is None:
        return {"printer": printer, "status": "not_configured", "due": False}
    now = time.time() if now is None else now
    state = glue._read_json(state_path(printer))
    if state.get("plate_id") != p["plate_id"]:
        state = {}
    anchor = glue._epoch(state.get("washed_at")) or glue._epoch(
        state.get("reported_at")
    )
    result = {
        "printer": printer,
        "plate_id": p["plate_id"],
        "plate_type": p["plate_type"],
        "washed_at": state.get("washed_at"),
        "reported_at": state.get("reported_at"),
        "timing": state.get("timing", "unknown"),
        "max_prints": p.get("max_prints", 5),
        "max_days": p.get("max_days", 7),
        "status": "unknown",
        "due": False,
        "fired": [],
        "confirm_command": f"3d plate-care washed --printer {printer}",
        "scope": "reminder only; not evidence of surface contamination",
    }
    if anchor is None:
        return result
    count = glue.count_prints(printer, anchor, history_for(printer))
    limits = glue.Limits(
        int(result["max_prints"]), float(result["max_days"]), str(config_path())
    )
    fired = glue.fired_limits(anchor, now, count.count, limits)
    result.update(
        status="inspection_due" if fired else "within_reminder_interval",
        due=bool(fired),
        fired=list(fired),
        prints_since_record=count.count,
        prints_exact=count.exact,
        elapsed_days=round(max(0, now - anchor) / 86400, 3),
    )
    return result


def note(
    printer: str, *, history_for: glue.HistoryFor = glue.moonraker_history
) -> str | None:
    v = evaluate(printer, history_for=history_for)
    if v["status"] == "not_configured":
        return None
    if v["status"] == "unknown":
        return f"Очистка пластины {printer}: дата мойки неизвестна. Осмотрите поверхность; при загрязнении промойте тёплой водой со средством для посуды и высушите."
    if not v["due"]:
        return None
    approximate = (
        "после сообщения о недавней мойке; точная дата неизвестна"
        if v["washed_at"] is None
        else "после записанной мойки"
    )
    return (
        f"Очистка пластины {printer}: пора осмотреть поверхность ({v['prints_since_record']} печатей, "
        f"{v['elapsed_days']} суток {approximate}). При загрязнении — тёплая вода и средство для посуды, затем сушка. "
        f"Это напоминание, не диагноз. Мойку отмечать только после выполнения: {v['confirm_command']}"
    )


def check_before_print(
    printer: str,
    *,
    gcode: Path | str | None = None,
    echo: Any = print,
    history_for: glue.HistoryFor = glue.moonraker_history,
) -> bool:
    if not handles(printer, gcode):
        return False
    v = evaluate(printer, history_for=history_for)
    echo(
        f"plate care {printer}: {v['status']}; {v['plate_type']}; cleaning policy replaces glue for this job"
    )
    if n := note(printer, history_for=history_for):
        echo(n)
    elif v.get("washed_at") is None:
        echo(
            "  owner reported a recent wash; exact wash date unknown, no repeat-wash demand"
        )
    return True


def require_bed_leveling(printer: str, adapter: Any) -> None:
    """U1 firmware may skip BED_MESH_CALIBRATE despite that command being in the file.

    This is a read-only opt-in launch gate, not a calibration or a configuration write.
    """
    p = policy(printer)
    if p is None or p.get("require_preprint_bed_leveling") is not True:
        return
    from printer_ops.base import PrinterRefused

    try:
        status = adapter.query("print_task_config")
        enabled = status.get("print_task_config", {}).get("auto_bed_leveling")
    except Exception as exc:  # noqa: BLE001 — unreadable native setting cannot authorize startup
        raise PrinterRefused(
            f"{printer}: cannot verify native Heated Bed Leveling: {exc}",
            command="printer start",
            remediation=[
                "Read the U1 print options and enable Heated Bed Leveling before retrying."
            ],
        ) from exc
    if enabled is not True:
        raise PrinterRefused(
            f"{printer}: Heated Bed Leveling is {enabled!r}; firmware can skip BED_MESH_CALIBRATE",
            command="printer start",
            remediation=[
                "Enable Heated Bed Leveling in the U1 print options, then retry. "
                "A calibration command in G-code alone does not prove that a fresh mesh will be measured."
            ],
        )
