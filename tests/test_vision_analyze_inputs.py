"""Evidence parsing preserves source bytes and the camera calibration's coordinate convention."""

from __future__ import annotations
import hashlib
import json
from pathlib import Path
import cv2
import numpy as np
import pytest
from commands import vision_inspect_analyze as cli
from errors import UsageError


def journal(tmp_path):
    rows = []
    rng = np.random.default_rng(42)
    for i in range(3):
        f = tmp_path / f"v{i}.png"
        cv2.imwrite(str(f), rng.integers(20, 220, (100, 120, 3), dtype=np.uint8))
        rows.append(
            {
                "path": str(f),
                "state": {
                    "toolhead": {"position": [0, 0, 90 + i, 0]},
                    "gcode_move": {"gcode_position": [0, 0, 10 + i, 0]},
                },
            }
        )
    p = tmp_path / "j.json"
    p.write_text(json.dumps({"frames": rows, "status": "restored"}))
    return p


def test_uses_gcode_height_not_offset_toolhead_height(tmp_path):
    p = journal(tmp_path)
    loaded = cli._read_inputs(p)
    heights = loaded.heights
    assert heights == [10.0, 11.0, 12.0]


@pytest.mark.parametrize(
    "bad", [[], None, {"frames": [{"path": "x", "state": {}}] * 3}]
)
def test_invalid_journal_is_a_structured_cli_refusal(tmp_path, bad):
    p = tmp_path / "j.json"
    p.write_text(json.dumps(bad))
    with pytest.raises(UsageError):
        cli.run([str(p), "--out", str(tmp_path / "out")])


@pytest.mark.parametrize("calibration", ["", "camera: [", "[]"])
def test_invalid_yaml_is_a_structured_cli_refusal(tmp_path, calibration):
    p = journal(tmp_path)
    cal = tmp_path / "cal.yaml"
    cal.write_text(calibration)
    with pytest.raises(UsageError):
        cli.run([str(p), "--out", str(tmp_path / "out"), "--calibration", str(cal)])


def test_relative_frames_are_resolved_from_journal_not_cwd(tmp_path, monkeypatch):
    p = journal(tmp_path)
    d = json.loads(p.read_text())
    for row in d["frames"]:
        row["path"] = Path(row["path"]).name
    p.write_text(json.dumps(d))
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    result = cli.run([str(p), "--out", str(tmp_path / "out")])
    assert result == 0 and (tmp_path / "out/report.json").exists()


def test_evidence_hashes_are_bound_to_the_bytes_actually_parsed(tmp_path, monkeypatch):
    from printer_ops import vision_multiview

    p = journal(tmp_path)
    original = p.read_bytes()
    image = tmp_path / "v0.png"
    original_image = image.read_bytes()
    match = vision_multiview.match_views
    injected = []

    def changing_match(images):
        tracks = match(images)
        p.write_text('{"frames":[]}')
        image.write_bytes(b"not the analyzed image")
        injected.append(True)
        return tracks

    monkeypatch.setattr(vision_multiview, "match_views", changing_match)
    assert cli.run([str(p), "--out", str(tmp_path / "out")]) == 0
    result = json.loads((tmp_path / "out/report.json").read_text())
    assert injected == [True]
    assert result["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert result["input_sha256"][0] == hashlib.sha256(original_image).hexdigest()


def test_calibration_hash_describes_parsed_bytes_even_if_source_changes(
    tmp_path, monkeypatch
):
    import yaml
    from printer_ops import vision_multiview
    from vision_geometry import CameraModel

    cam = CameraModel(
        120,
        100,
        100,
        100,
        60,
        50,
        (0, 0, 0, 0, 0),
        (0, 0, 0),
        (-110, -110, 350),
        bed=(0, 0, 220, 220),
    )
    p = tmp_path / "camera.yaml"
    p.write_text(yaml.safe_dump({"camera": cam.to_yaml()}))
    original = p.read_bytes()
    points = np.array([[30.0, 40.0, 0.0]])
    heights = [10.0, 40.0, 80.0]
    tracks = np.stack([cam.project(points, z) for z in heights], axis=1)
    reconstruct = vision_multiview.reconstruct

    def changing_reconstruction(*args):
        result = reconstruct(*args)
        p.write_text("changed after parsing")
        return result

    monkeypatch.setattr(vision_multiview, "reconstruct", changing_reconstruction)
    result = cli._metric(
        p, [np.zeros((100, 120, 3), dtype=np.uint8)] * 3, heights, tracks
    )
    assert result["calibration_sha256"] == hashlib.sha256(original).hexdigest()
