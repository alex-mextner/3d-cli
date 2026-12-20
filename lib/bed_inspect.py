"""Explicit multi-frame bed diagnostics. Never resumes, cancels, homes or publishes references."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import bed_photo
import bed_view
from errors import GateFailure, UsageError
from printer_ops.bed_inspect_capture import (
    classify_frame,
    exposure_problem,
    snapshot,
    take_frame,
)
from printer_ops.bed_inspection import Observation, summarize
from printer_ops.bed_light import LightSession, write_block

USAGE = """3d printer bed inspect NAME [--frames 3..9] [--out DIR] [--json]
3d printer bed inspect NAME --heights 30,60 --part-height 0 [--yes] [--out DIR] [--json]
3d printer bed inspect --report DIR/report.json

Save fresh lit raw frames and exposure telemetry; require independent trustworthy agreement.
Stationary by default: permitted on a paused/printing machine, diagnostic-only, NEVER certifies
an active job's bed empty. Optional multi-height scan needs an IDLE, homed printer, a verified
head parking pose and explicit --part-height (upper bound on any object). It is a read-only plan
unless --yes is present. All heights are checked before moving; guarded Z only, then restore.
Saves report.json and contact-sheet.jpg. Missing references/light/visibility/motion telemetry,
duplicate or stale images => UNKNOWN. Never resumes, cancels, homes or creates a reference.
--paused-file FILE requires the exact native dirty-bed pause before any light/camera action.
--report re-evaluates saved historical evidence offline; it does not inspect the current bed.
No 3D reconstruction or proof of physical absence is claimed.
"""


def _options(frames: int, heights: Sequence[float], part_height: float | None) -> None:
    if not 3 <= frames <= 9:
        raise UsageError(
            "--frames must be between 3 and 9", command="printer bed inspect"
        )
    if heights and (len(heights) > 5 or len(set(heights)) != len(heights)):
        raise UsageError(
            "--heights needs one to five distinct finite heights",
            command="printer bed inspect",
        )
    if any(not math.isfinite(z) or z <= 0 for z in heights):
        raise UsageError(
            "--heights must be finite positive millimetres",
            command="printer bed inspect",
        )
    if heights and part_height is None:
        raise UsageError(
            "height scan needs explicit --part-height upper bound",
            command="printer bed inspect",
        )
    bed_photo.check_part_height(part_height)


def _plans(
    device: Any,
    cfg: Any,
    adapter: Any,
    heights: Sequence[float],
    part_height: float | None,
    clock: Callable[[], float],
) -> tuple[Any, list[Any]]:
    motion = bed_view.read_motion(adapter)
    plans = [
        bed_photo.plan_lift(
            device, adapter, cfg, motion, lift=z, part_height_mm=part_height, view=None
        )
        for z in heights
    ]
    before = snapshot(adapter, clock)
    why = exposure_problem(before, before, cfg.reference_park_xy)
    if why:
        raise GateFailure(
            f"no inspection movement: {why}", command="printer bed inspect"
        )
    return motion, plans


def _checkpoint(out: Path, doc: dict[str, Any]) -> None:
    partial = {
        **doc,
        "bed": "unknown",
        "automatic_action": "none",
        "reconstruction": "not_performed",
        "capture_complete": False,
    }
    tmp = out / "report.json.tmp"
    tmp.write_text(json.dumps(partial, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(out / "report.json")


def _series(
    device: Any,
    cfg: Any,
    adapter: Any,
    camera: Any,
    light: Any,
    out: Path,
    doc: dict[str, Any],
    frames: int,
    key: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    judge: Callable[..., dict[str, Any]],
) -> None:
    for _ in range(frames):
        try:
            row = take_frame(
                device,
                cfg,
                adapter=adapter,
                camera=camera,
                light=light,
                out=out,
                index=len(doc["observations"]),
                view_key=key,
                clock=clock,
                judge=judge,
            )
            doc["observations"].append(row)
        except (
            Exception
        ) as exc:  # save partial evidence, never turn camera failure into clearance
            doc["errors"].append(f"{type(exc).__name__}: {exc}")
        _checkpoint(out, doc)
        sleep(1.0)


def _scan(
    device: Any,
    cfg: Any,
    adapter: Any,
    heights: Sequence[float],
    part_height: float | None,
    doc: dict[str, Any],
    capture: Callable[[str], None],
    clock: Callable[[], float],
) -> None:
    with bed_view.view_lock(device.name) as held:
        if not held or bed_view._read_pending(device.name) is not None:
            raise GateFailure(
                "another/displaced bed inspection exists; no movement",
                command="printer bed inspect",
            )
        start, plans = _plans(device, cfg, adapter, heights, part_height, clock)
        assert start.z is not None

        def same_job(motion: bed_view.Motion) -> None:
            if motion.filename != start.filename:
                raise bed_view.MoveRefused("last job changed; no inspection movement")

        with bed_view.terminate_as_exit():
            bed_view._write_pending(device.name, start, clock())
            doc["restored"] = False
            _checkpoint(Path(doc["output_dir"]), doc)
            try:
                for plan in plans:
                    bed_view.guarded_z_move(
                        adapter,
                        to_gcode_z=plan.target_z - start.offset,
                        floor=plan.floor,
                        ceiling=plan.ceiling,
                        target_toolhead_z=plan.target_z,
                        veto=same_job,
                    )
                    capture(f"{plan.target_z:g}")
            except Exception as exc:
                doc["errors"].append(f"{type(exc).__name__}: {exc}")
            finally:
                try:
                    error = bed_view.restore_physical_z(adapter, start.z, veto=same_job)
                except Exception as exc:
                    error = str(exc)
                doc["restored"], doc["restore_error"] = error is None, error
                if error is None:
                    bed_view._clear_pending(device.name)
                _checkpoint(Path(doc["output_dir"]), doc)


def _contact_sheet(out: Path, rows: Sequence[dict[str, Any]]) -> str | None:
    from PIL import Image, ImageDraw

    if not rows:
        return None
    sheet = Image.new(
        "RGB", (480 * min(3, len(rows)), 300 * math.ceil(len(rows) / 3)), "white"
    )
    draw = ImageDraw.Draw(sheet)
    for n, row in enumerate(rows):
        x, y = n % 3 * 480, n // 3 * 300
        try:
            with Image.open(row["path"]) as image:
                image.thumbnail((480, 270))
                sheet.paste(image.convert("RGB"), (x, y))
        except OSError:
            draw.text((x + 8, y + 20), "FRAME NOT DECODABLE", fill="black")
        o = row["observation"]
        draw.text(
            (x + 8, y + 272),
            f"{n + 1}: Z={o['z']} {o['bed']} | diagnostic evidence",
            fill="black",
        )
    path = out / "contact-sheet.jpg"
    sheet.save(path, quality=85)
    return str(path)


def _finish(out: Path, doc: dict[str, Any], expected: Sequence[str]) -> dict[str, Any]:
    result = summarize(
        [Observation(**row["observation"]) for row in doc["observations"]],
        expected_views=expected,
    )
    doc.update(result)
    identities = {
        (
            row["telemetry"]["before"].get("filename"),
            row["telemetry"]["before"].get("state"),
        )
        for row in doc["observations"]
    }
    if len(identities) > 1:
        doc["errors"].append(
            "job/state changed between observations; not one inspection context"
        )
    doc["capture_complete"] = True
    if doc["errors"] or not doc["restored"]:
        doc["bed"] = "unknown"
    try:
        doc["contact_sheet"] = _contact_sheet(out, doc["observations"])
    except (
        Exception
    ) as exc:  # loss of a convenience sheet never loses the raw frames or report
        doc["contact_sheet_error"] = str(exc)
    doc["expected_views"] = list(expected)
    (out / "report.json").write_text(
        json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    )
    return doc


def require_dirty_pause(adapter: Any, filename: str, heights: Sequence[float]) -> None:
    if heights:
        raise UsageError(
            "automatic pause inspection is stationary only",
            command="printer bed inspect",
        )
    state = adapter.query("print_stats&pause_resume&virtual_sdcard&webhooks")
    stats = state.get("print_stats") or {}
    exc = stats.get("exception") or {}
    matches = (
        stats.get("state") == "paused"
        and stats.get("filename") == filename
        and (state.get("pause_resume") or {}).get("is_paused") is True
        and (state.get("virtual_sdcard") or {}).get("is_active") is False
        and (state.get("webhooks") or {}).get("state") == "ready"
        and exc.get("id") == 532
        and exc.get("code") == 1
    )
    if not matches:
        raise GateFailure(
            "dirty-bed pause or exact job no longer matches; nothing inspected",
            command="printer bed inspect",
        )


def inspect_bed(
    device: Any,
    cfg: Any,
    *,
    adapter: Any,
    camera: Any,
    out: Path,
    frames: int = 3,
    paused_file: str | None = None,
    heights: Sequence[float] = (),
    part_height: float | None = None,
    yes: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    light_factory: Callable[..., Any] = LightSession,
    judge: Callable[..., dict[str, Any]] = classify_frame,
) -> dict[str, Any]:
    _options(frames, heights, part_height)
    if paused_file is not None:
        require_dirty_pause(adapter, paused_file, heights)
    if heights:
        _plans(device, cfg, adapter, heights, part_height, clock)
        if not yes:
            return {
                "printer": device.name,
                "bed": "unknown",
                "dry_run": True,
                "planned_heights": list(heights),
                "automatic_action": "none",
            }
    if out.exists():
        raise UsageError(
            "output directory exists; evidence is never overwritten",
            command="printer bed inspect",
        )
    out.mkdir(parents=True, exist_ok=False)
    doc: dict[str, Any] = {
        "schema": 1,
        "output_dir": str(out),
        "printer": device.name,
        "captured_at": clock(),
        "dry_run": False,
        "observations": [],
        "errors": [],
        "restored": True,
        "restore_error": None,
    }
    expected = [f"{z:g}" for z in heights] if heights else ["stationary"]
    _checkpoint(out, doc)
    with light_factory(
        adapter,
        cfg.light,
        printing_ok=True,
        blocked=write_block(device),
        note="bed inspection series",
        sleep=sleep,
    ) as light:
        light.on()

        def capture(key: str) -> None:
            sleep(
                1.0
            )  # settle after a move; exposure telemetry separately verifies motion has ended
            _series(
                device,
                cfg,
                adapter,
                camera,
                light,
                out,
                doc,
                frames,
                key,
                sleep,
                clock,
                judge,
            )

        try:
            if heights:
                _scan(device, cfg, adapter, heights, part_height, doc, capture, clock)
            else:
                capture("stationary")
        except Exception as exc:
            doc["errors"].append(f"{type(exc).__name__}: {exc}")
    if paused_file is not None:
        doc["paused_file"] = paused_file
        # A diagnostic triggered by an active job never becomes an idle-bed certificate,
        # even when that job finishes or is resumed during the exposures.
        doc["errors"].append(
            "native pause diagnostic only; not an empty-bed authorization"
        )
    return _finish(out, doc, expected)


def replay(path: Path) -> dict[str, Any]:
    doc = json.loads(path.read_text())
    rows = doc["observations"]
    for row in rows:
        image = Path(row["path"])
        if (
            not image.is_file()
            or hashlib.sha256(image.read_bytes()).hexdigest()
            != row["observation"]["sha256"]
        ):
            raise UsageError(
                "saved frame is missing or its SHA-256 differs",
                command="printer bed inspect",
            )
    result = summarize(
        [Observation(**row["observation"]) for row in rows],
        expected_views=doc.get("expected_views"),
    )
    if (
        doc.get("errors")
        or doc.get("restored") is not True
        or doc.get("capture_complete") is not True
    ):
        result["bed"] = "unknown"
    return {
        **result,
        "historical": True,
        "source": str(path),
        "current_bed_inspected": False,
    }


def _inspect_args(args: argparse.Namespace) -> dict[str, Any]:
    if not args.name:
        raise UsageError("printer name is required", command="printer bed inspect")
    from printer_ops import make_adapter
    from printer_ops.bed import bed_config, evidence_dir
    from printer_ops.devices import get_device
    import bed_state

    device = get_device(args.name)
    cfg = bed_config(device)
    try:
        heights = (
            [float(value) for value in args.heights.split(",")] if args.heights else []
        )
    except ValueError as exc:
        raise UsageError(
            "--heights needs comma-separated millimetres",
            command="printer bed inspect",
        ) from exc
    out = args.out or evidence_dir() / f"{time.time_ns()}-{device.name}-inspection"
    return inspect_bed(
        device,
        cfg,
        adapter=make_adapter(device),
        camera=bed_state.camera_for(device, cfg),
        out=out,
        frames=args.frames,
        paused_file=args.paused_file,
        heights=heights,
        part_height=args.part_height,
        yes=args.yes,
    )


def main(argv: list[str]) -> int:
    if not argv or "--help" in argv or "-h" in argv:
        print(USAGE)
        return 0 if argv else 1
    ap = argparse.ArgumentParser(prog="3d printer bed inspect")
    ap.add_argument("name", nargs="?")
    ap.add_argument("--report", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--frames", type=int, default=3)
    ap.add_argument("--heights")
    ap.add_argument(
        "--paused-file",
        help="require this exact native dirty-bed pause; stationary only",
    )
    ap.add_argument("--part-height", type=float)
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    result = replay(args.report) if args.report else _inspect_args(args)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("dry_run") or result["bed"] == "clear" else 1


if __name__ == "__main__":
    from errors import ThreeDError

    try:
        sys.exit(main(sys.argv[1:]))
    except ThreeDError as exc:
        print(exc.render(), file=sys.stderr)
        sys.exit(exc.exit_code)
