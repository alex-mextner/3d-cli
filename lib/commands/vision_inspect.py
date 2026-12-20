"""Explicit controlled Z inspection; printer firmware must provide persistent interlocks."""

from __future__ import annotations
import argparse
import json
import time
from pathlib import Path
from typing import Any
from cli.registry import Command
from errors import UsageError

USAGE = (
    "vision-inspect NAME --offsets 5,15,30 --out DIR [--yes] [--pause --job FILENAME]"
)


def require_interlocks(config: dict) -> None:
    # Moonraker strips comments: validate executable guard content, at the start.
    guard = """{% if printer.save_variables.variables.vi_pending|default(0)|int or printer['gcode_macro _VI_STATE'].active|int %}
    {action_raise_error("Camera inspection/recovery pending; verified return required")}
    {% endif %}"""
    for key in ("gcode_macro RESUME", "gcode_macro START_PRINT"):
        code = (config.get(key) or {}).get("gcode", "")
        code = "\n".join(
            line for line in code.splitlines() if not line.lstrip().startswith("#")
        )
        if not "".join(code.split()).startswith("".join(guard.split())):
            raise UsageError(
                "firmware resume/start interlocks are not installed first",
                command="vision-inspect",
            )
    if "variable_token" not in config.get("gcode_macro _VI_STATE", {}):
        raise UsageError(
            "transaction-owned inspection firmware is not installed",
            command="vision-inspect",
        )
    if "gcode_macro VI_BEGIN" not in config:
        raise UsageError("inspection firmware missing", command="vision-inspect")


def _pause_for_inspection(args: Any, a: Any, state: dict[str, Any]) -> dict[str, Any]:
    from printer_ops.inspection_motion import snapshot

    if args.pause and state["print_stats"]["state"] == "printing":
        if not args.yes or args.job != state["print_stats"]["filename"]:
            raise UsageError(
                "pausing needs --yes and exact --job filename", command="vision-inspect"
            )
        a.run_gcode("PAUSE")
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            state = snapshot(a)
            if (
                state["print_stats"]["state"] == "paused"
                and state["pause_resume"]["is_paused"]
            ):
                break
            time.sleep(0.5)
    return state


def run(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, usage="3d " + USAGE)
    ap.add_argument("name")
    ap.add_argument("--offsets", default="5,15,30")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--pause", action="store_true")
    ap.add_argument("--job")
    if not argv or argv == ["--help"] or argv == ["-h"]:
        ap.print_help()
        return 0 if argv else 1
    args = ap.parse_args(argv)
    from printer_ops import make_adapter
    from printer_ops.devices import get_device
    from printer_ops.inspection_motion import plan, snapshot

    d = get_device(args.name)
    a: Any = make_adapter(d, timeout=10)
    if d.access != "full":
        raise UsageError(
            "inspection needs full-access device", command="vision-inspect"
        )
    config = a.query("configfile")["configfile"]["config"]
    require_interlocks(config)
    try:
        offsets = [float(s) for s in args.offsets.split(",")]
    except ValueError as exc:
        raise UsageError(
            "finite comma-separated Z offsets required", command="vision-inspect"
        ) from exc
    from printer_ops.inspection_motion import validate_offsets

    try:
        validate_offsets(offsets)
    except ValueError as exc:
        raise UsageError(str(exc), command="vision-inspect") from exc
    if args.yes and args.out.exists():
        raise UsageError(
            "output exists; evidence is never overwritten", command="vision-inspect"
        )
    state = snapshot(a)
    state = _pause_for_inspection(args, a, state)
    try:
        targets = plan(state, offsets)
    except ValueError as exc:
        raise UsageError(str(exc), command="vision-inspect") from exc
    if not args.yes:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "targets": targets,
                    "floor": state["gcode_move"]["gcode_position"][2],
                }
            )
        )
        return 0
    if args.out.exists():
        raise UsageError(
            "output exists; evidence is never overwritten", command="vision-inspect"
        )
    return _capture(args, d, a, offsets)


def _capture(args: Any, d: Any, a: Any, offsets: list[float]) -> int:
    from printer_ops.inspection_motion import scan
    from printer_ops.camera import open_camera, camera_spec
    from printer_ops.bed_light import LightSession

    camera = open_camera(d, camera_spec(d))
    args.out = args.out.expanduser().resolve()
    args.out.mkdir(parents=True)

    def take(index, state):
        camera.keepalive()
        frame = camera.grab()
        path = args.out / f"frame-{index:02d}.jpg"
        path.write_bytes(frame.jpeg)
        return str(path)

    with LightSession(
        a, printing_ok=True, note="authorized recoverable inspection"
    ) as light:
        light.on()
        result = scan(a, offsets, args.out / "journal.json", take)
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "restored" and not result["errors"] else 1


COMMAND = Command(
    name="vision-inspect",
    group="PRINTER",
    summary="Recoverable Z camera scan with firmware interlocks",
    usage=USAGE,
    run=run,
)
