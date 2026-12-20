"""Offline analysis of a recorded inspection; no printer connections or control."""

from __future__ import annotations
import argparse
import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from cli.registry import Command
from errors import MissingDependency, UsageError


@dataclass
class LoadedInputs:
    document: dict[str, Any]
    images: list[Any]
    heights: list[float]
    journal_hash: str
    image_hashes: list[str]


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _gcode_height(row: dict[str, Any]) -> float:
    state = _mapping(row.get("state"), "frame state")
    move = _mapping(state.get("gcode_move"), "G-code coordinates")
    position = move.get("gcode_position")
    if not isinstance(position, list) or len(position) < 3:
        raise ValueError(
            "frame needs G-code XYZ; toolhead coordinates are not interchangeable"
        )
    z = position[2]
    if isinstance(z, bool) or not isinstance(z, (int, float)) or not math.isfinite(z):
        raise ValueError("frame needs finite numeric G-code Z")
    return float(z)


def _read_inputs(path: Path) -> LoadedInputs:
    import cv2
    import numpy as np

    raw = path.read_bytes()
    doc = _mapping(json.loads(raw), "inspection journal")
    frames = doc.get("frames", [])
    if not isinstance(frames, list) or not 3 <= len(frames) <= 8:
        raise ValueError("three to eight recorded frames required")
    loaded = LoadedInputs(doc, [], [], hashlib.sha256(raw).hexdigest(), [])
    for item in frames:
        row = _mapping(item, "frame")
        z = _gcode_height(row)
        name = row.get("path")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("frame path must be a non-empty string")
        image_path = Path(name).expanduser()
        if not image_path.is_absolute():
            image_path = path.parent / image_path
        data = image_path.read_bytes()
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError(f"unreadable image: {image_path}")
        loaded.images.append(image)
        loaded.heights.append(z)
        loaded.image_hashes.append(hashlib.sha256(data).hexdigest())
    return loaded


def _camera(calibration: Path) -> tuple[Any, str]:
    import yaml
    from vision_geometry import CameraModel

    data = calibration.read_bytes()
    try:
        raw = _mapping(yaml.safe_load(data), "calibration")
    except yaml.YAMLError as exc:
        raise ValueError("invalid calibration YAML") from exc
    cam = CameraModel.from_yaml(_mapping(raw.get("camera", raw), "camera calibration"))
    values = [cam.fx, cam.fy, cam.cx, cam.cy, *cam.dist, *cam.rvec, *cam.tvec, *cam.bed]
    if not all(math.isfinite(x) for x in values) or cam.fx <= 0 or cam.fy <= 0:
        raise ValueError("calibration needs finite values and positive focal lengths")
    return cam, hashlib.sha256(data).hexdigest()


def _metric(
    calibration: Path, images: list[Any], heights: list[float], tracks: Any
) -> dict[str, Any]:
    from printer_ops.vision_multiview import reconstruct

    cam, digest = _camera(calibration)
    if images[0].shape[:2] != (cam.height, cam.width):
        raise ValueError(
            "calibration resolution differs from actual frames; do not guess a crop or scale"
        )
    result = reconstruct(cam, heights, tracks)
    result["calibration_sha256"] = digest
    return result


def _save(out: Path, result: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=False)
    points = result.pop("points_mm", [])
    if points:
        cloud = out / "surface.ply"
        header = f"ply\nformat ascii 1.0\ncomment diagnostic sparse points, not empty-space proof\nelement vertex {len(points)}\nproperty float x\nproperty float y\nproperty float z\nend_header\n"
        cloud.write_text(
            header + "".join(" ".join(f"{n:.6f}" for n in p) + "\n" for p in points)
        )
        result["point_cloud"] = str(cloud)
    (out / "report.json").write_text(json.dumps(result, indent=2) + "\n")


def run(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("journal", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument(
        "--calibration",
        type=Path,
        help="explicit metric camera YAML; uncalibrated scans never produce guessed 3D",
    )
    if not argv or argv in (["-h"], ["--help"]):
        ap.print_help()
        return 0 if argv else 1
    args = ap.parse_args(argv)
    from printer_ops.vision_multiview import match_views, describe_uncalibrated

    try:
        if args.out.exists():
            raise ValueError("output exists; evidence is not overwritten")
        loaded = _read_inputs(args.journal)
        doc, images, heights = loaded.document, loaded.images, loaded.heights
        tracks = match_views(images)
        result = (
            _metric(args.calibration, images, heights, tracks)
            if args.calibration
            else describe_uncalibrated(tracks)
        )
        result.update(
            historical=True,
            current_bed_inspected=False,
            automatic_action="none",
            source=str(args.journal),
            source_sha256=loaded.journal_hash,
            input_sha256=loaded.image_hashes,
            recorded_motion_status=doc.get("status"),
            frames=len(images),
            heights_mm=heights,
        )
        _save(args.out, result)
    except ImportError as exc:
        raise MissingDependency(
            exc.name or "vision analysis dependencies",
            install="uv sync --extra vision",
            degrades="offline multiview analysis is unavailable",
        ) from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UsageError(str(exc), command="vision-inspect-analyze") from exc
    print(json.dumps(result, indent=2))
    return 0


COMMAND = Command(
    name="vision-inspect-analyze",
    group="PRINTER",
    summary="Offline multiview matching and calibrated sparse surface reconstruction",
    usage="vision-inspect-analyze JOURNAL --out DIR [--calibration FILE.yaml]",
    run=run,
)
