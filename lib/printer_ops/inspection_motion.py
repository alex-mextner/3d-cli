"""Z-only inspection driver. Firmware interlocks are required by the CLI.

The journal survives host failures; firmware SAVE_VARIABLE survives controller restart.
A failed restoration is never permission to resume, clear a pause, home or invent an origin.
"""

from __future__ import annotations
import json
import math
import os
import secrets
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

QUERY = "toolhead&gcode_move&print_stats&virtual_sdcard&pause_resume&webhooks&save_variables"


def snapshot(adapter: Any) -> dict[str, Any]:
    return adapter.query(QUERY)


def _check_state(state: dict[str, Any]) -> None:
    head = state["toolhead"]
    ps = state["print_stats"]
    if state["webhooks"]["state"] != "ready" or head["homed_axes"] != "xyz":
        raise ValueError("known homed XYZ and ready controller required")
    if (
        ps["state"] not in ("standby", "complete", "cancelled", "paused")
        or state["virtual_sdcard"]["is_active"]
    ):
        raise ValueError("confirmed idle/pause required before inspection")
    if ps["state"] == "paused" and not state["pause_resume"]["is_paused"]:
        raise ValueError("pause not acknowledged")
    if state["save_variables"]["variables"].get("vi_pending", 0):
        raise ValueError("previous inspection needs recovery")


def validate_offsets(offsets: Sequence[float]) -> None:
    if not offsets or len(offsets) > 8 or len(set(offsets)) != len(offsets):
        raise ValueError("one to eight distinct positive offsets required")
    if any(not math.isfinite(x) or not 0 < x <= 100 for x in offsets):
        raise ValueError("offsets must be finite, positive and at most 100 mm")


def plan(state: dict[str, Any], offsets: Sequence[float]) -> list[float]:
    _check_state(state)
    validate_offsets(offsets)
    head, gm = state["toolhead"], state["gcode_move"]
    z = float(gm["gcode_position"][2])
    physical = float(head["position"][2])
    ceiling = float(head["axis_maximum"][2]) - 2
    if not all(math.isfinite(x) for x in (z, physical, ceiling)):
        raise ValueError("finite settled positions required")
    if any(physical + x > ceiling or z + x > ceiling for x in offsets):
        raise ValueError("inspection exceeds safe axis ceiling")
    # Round toward the original floor: wire formatting must not exceed a limit.
    targets = [math.floor((z + x) * 1000) / 1000 for x in offsets]
    if any(t <= z for t in targets):
        raise ValueError("offset too small for 0.001 mm motion resolution")
    return targets


def save_journal(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def same_context(before: dict[str, Any], after: dict[str, Any]) -> None:
    for name, keys in {
        "print_stats": ["filename", "state"],
        "virtual_sdcard": ["file_position", "is_active"],
        "pause_resume": ["is_paused"],
        "toolhead": ["homed_axes", "extruder"],
        "gcode_move": ["homing_origin"],
        "webhooks": ["state"],
    }.items():
        for key in keys:
            if before[name].get(key) != after[name].get(key):
                raise ValueError(f"inspection context changed: {name}.{key}")


def verify_return(before: dict[str, Any], after: dict[str, Any]) -> None:
    same_context(before, after)
    for obj, key in [("toolhead", "position"), ("gcode_move", "gcode_position")]:
        a, b = before[obj][key], after[obj][key]
        if any(
            not math.isfinite(y) or abs(x - y) > 0.05 for x, y in zip(a, b, strict=True)
        ):
            raise ValueError(f"return {obj}.{key} mismatch")
    for key in (
        "absolute_coordinates",
        "absolute_extrude",
        "speed_factor",
        "extrude_factor",
    ):
        if before["gcode_move"][key] != after["gcode_move"][key]:
            raise ValueError(f"parser state not restored: {key}")
    if after["save_variables"]["variables"].get("vi_pending", 1):
        raise ValueError("firmware recovery interlock still latched")


def scan(
    adapter: Any,
    offsets: Sequence[float],
    journal: Path,
    capture: Callable[[int, dict[str, Any]], str],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    before = snapshot(adapter)
    targets = plan(before, offsets)
    if journal.exists():
        raise ValueError("never overwrite an inspection journal")
    doc: dict[str, Any] = {
        "status": "prepared",
        "before": before,
        "targets": targets,
        "frames": [],
        "errors": [],
        "physical_encoder_verification": False,
        "automatic_resume": False,
    }
    save_journal(journal, doc)
    token = secrets.randbelow(1073741823) + 1
    doc["transaction_token"] = token
    save_journal(journal, doc)
    attempted = False
    try:
        attempted = True  # an ambiguous BEGIN timeout must leave a recovery record
        adapter.run_gcode(f"VI_BEGIN TOKEN={token}")
        doc["status"] = "inspecting"
        save_journal(journal, doc)
        for i, z in enumerate(targets):
            same_context(before, snapshot(adapter))
            adapter.run_gcode(f"VI_MOVE TOKEN={token} Z={z:.3f}")
            sleep(1.5)
            state = snapshot(adapter)
            same_context(before, state)
            image = capture(i, state)
            same_context(before, snapshot(adapter))
            doc["frames"].append(
                {"path": image, "state": state, "captured_at": time.time()}
            )
            save_journal(journal, doc)
    except Exception as exc:
        doc["errors"].append(f"{type(exc).__name__}: {exc}")
    finally:
        if attempted:
            try:
                adapter.run_gcode(f"VI_RETURN TOKEN={token}")
                doc["after"] = snapshot(adapter)
                verify_return(before, doc["after"])
                doc["status"] = "restored"
            except Exception as exc:
                doc["status"] = "recovery_required"
                doc["errors"].append(f"return: {type(exc).__name__}: {exc}")
            save_journal(journal, doc)
    return doc
