from __future__ import annotations
import json
from pathlib import Path
from .workflow_helper import run_cli


def test_multiview_help_and_invalid_journal_are_offline(tmp_path: Path) -> None:
    p = run_cli(tmp_path, "vision-inspect-analyze", "--help")
    assert p.returncode == 0 and "--calibration" in p.stdout
    path = tmp_path / "journal.json"
    path.write_text(json.dumps({"frames": []}))
    p = run_cli(
        tmp_path, "vision-inspect-analyze", str(path), "--out", str(tmp_path / "out")
    )
    assert p.returncode != 0 and "three" in p.stderr.lower()
    assert "Traceback" not in p.stderr


def test_uncalibrated_real_image_series_produces_diagnostic_not_cloud(
    tmp_path: Path,
) -> None:
    import cv2
    import numpy as np

    image = np.random.default_rng(8).integers(40, 200, (180, 240), dtype=np.uint8)
    frames = []
    for i in range(3):
        f = tmp_path / f"f{i}.jpg"
        cv2.imwrite(
            str(f),
            cv2.warpAffine(
                image,
                np.asarray([[1, 0, 8 * i], [0, 1, 0]], dtype=np.float32),
                (240, 180),
            ),
        )
        frames.append(
            {
                "path": str(f),
                "state": {
                    "toolhead": {"position": [0, 0, 10 * i, 0]},
                    "gcode_move": {"gcode_position": [0, 0, 10 * i, 0]},
                },
            }
        )
    path = tmp_path / "journal.json"
    path.write_text(json.dumps({"status": "restored", "frames": frames}))
    p = run_cli(
        tmp_path, "vision-inspect-analyze", str(path), "--out", str(tmp_path / "out")
    )
    assert p.returncode == 0, p.stderr
    result = json.loads(p.stdout)
    assert (
        result["reconstruction"] == "unavailable_uncalibrated"
        and result["bed"] == "unknown"
    )
    assert (tmp_path / "out/report.json").exists() and not (
        tmp_path / "out/surface.ply"
    ).exists()


def test_calibrated_pixel_series_exports_metric_plane_as_ply(tmp_path: Path) -> None:
    import cv2
    import numpy as np
    import yaml
    from vision_geometry import CameraModel

    cam = CameraModel(
        640,
        480,
        500,
        500,
        320,
        240,
        (0, 0, 0, 0, 0),
        (0, 0, 0),
        (-110, -110, 350),
        bed=(0, 0, 220, 220),
    )
    pattern = np.random.default_rng(5).integers(40, 210, (440, 440, 3), dtype=np.uint8)
    filtered = cv2.GaussianBlur(pattern, (3, 3), 0.5)
    src = np.asarray([[0, 0], [439, 0], [439, 439], [0, 439]], dtype=np.float32)
    plane = np.asarray([[0, 0, 0], [220, 0, 0], [220, 220, 0], [0, 220, 0]], float)
    frames = []
    for i, z in enumerate((10, 40, 80)):
        dst = cam.project(plane, z).astype(np.float32)
        im = cv2.warpPerspective(
            filtered, cv2.getPerspectiveTransform(src, dst), (640, 480)
        )
        f = tmp_path / f"p{i}.png"
        cv2.imwrite(str(f), im)
        frames.append(
            {
                "path": str(f),
                "state": {
                    "toolhead": {"position": [0, 0, z, 0]},
                    "gcode_move": {"gcode_position": [0, 0, z, 0]},
                },
            }
        )
    journal = tmp_path / "j.json"
    journal.write_text(
        json.dumps(
            {
                "status": "restored",
                "data_origin": "synthetic textured plane",
                "frames": frames,
            }
        )
    )
    cal = tmp_path / "camera.yaml"
    cal.write_text(yaml.safe_dump({"camera": cam.to_yaml()}))
    p = run_cli(
        tmp_path,
        "vision-inspect-analyze",
        str(journal),
        "--out",
        str(tmp_path / "cloud"),
        "--calibration",
        str(cal),
    )
    assert p.returncode == 0, p.stderr
    result = json.loads(p.stdout)
    assert result["accepted_points"] >= 20 and not result["physical_absence_proven"]
    lines = (
        (tmp_path / "cloud/surface.ply")
        .read_text()
        .split("end_header\n")[1]
        .splitlines()
    )
    heights = np.asarray([float(line.split()[2]) for line in lines])
    assert np.median(np.abs(heights)) < 0.5
