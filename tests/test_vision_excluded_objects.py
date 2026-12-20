"""Excluded objects are intent, not missing parts. All tests are offline."""

from __future__ import annotations
import json
from dataclasses import replace
from unittest.mock import Mock
import pytest
from printer_ops import vision as V

A = {"name": "A", "polygon": [[20, 20], [40, 20], [40, 40], [20, 40]]}
B = {"name": "B", "polygon": [[120, 120], [140, 120], [140, 140], [120, 140]]}


def raw(excluded=()):
    return {"objects": [A, B], "excluded_objects": list(excluded)}


def test_context_queries_and_filters_firmware_exclusions(monkeypatch):
    st = {
        "gcode_move": {"gcode_position": [0, 0, 4]},
        "toolhead": {"position": [0, 0, 4]},
        "print_stats": {"filename": "one.gcode"},
        "exclude_object": raw(["A"]),
    }
    urls = []

    def get(url, timeout):
        urls.append(url)
        return 200, json.dumps({"result": {"status": st}}).encode(), {}

    monkeypatch.setattr(V, "_get", get)
    ctx = V.ContextTap("127.0.0.1").poll()
    assert len(ctx.objects) == 1
    assert "excluded_objects" in urls[0]
    assert ctx.selection.active_names == ("B",)
    assert ctx.selection.excluded_names == ("A",)
    st["print_stats"]["filename"] = "two.gcode"
    st["exclude_object"] = raw()
    nxt = V.ContextTap("127.0.0.1").poll()
    assert len(nxt.objects) == 2 and not nxt.selection.excluded_names


@pytest.mark.parametrize("excluded", [[], ["A"], ["A", "B"]])
def test_selection_exactly_tracks_firmware(excluded):
    from printer_ops.object_selection import parse_selection

    sel = parse_selection(raw(excluded))
    assert set(sel.active_names) == {"A", "B"} - set(excluded)
    assert set(sel.excluded_names) == set(excluded)


@pytest.mark.parametrize(
    "payload",
    [
        {"objects": [A, B]},
        raw(["TYPO"]),
        raw(["a"]),
        {"objects": [A, A], "excluded_objects": []},
        {"objects": [A, B], "excluded_objects": "A"},
        {
            "objects": [{"name": "A", "polygon": [[0, 0], [1, 1], [float("nan"), 0]]}],
            "excluded_objects": ["A"],
        },
    ],
)
def test_bad_selection_never_becomes_an_empty_or_healthy_print(payload):
    from printer_ops.object_selection import parse_selection

    with pytest.raises(ValueError):
        parse_selection(payload)


def test_active_masks_exclude_skipped_but_hazard_roi_keeps_bed():
    import numpy as np
    import vision_geometry as vg
    from vision_detect import PrintGeometry
    from printer_ops.object_selection import parse_selection

    cam = vg.bundled_calibration("Snapmaker U1")
    sel = parse_selection(raw(["A"]))
    ctx = V.PrintContext("one.gcode", 4, 50, 50, sel.active_polygons, selection=sel)
    geo = PrintGeometry(cam, scene=False, growth=False)
    m = geo.masks(ctx, (270, 480))
    expected = vg.wall_mask(cam, 4, (270, 480), [B["polygon"]])
    assert np.array_equal(m["wall"], expected)
    assert m["ignored"].any()
    assert not (m["ignored"] & m["silhouette"]).any()
    assert (m["roi"] & m["ignored"]).any()  # never erase global debris protection


def test_changing_exclusions_resets_geometry_votes_even_same_file():
    import numpy as np
    import vision_geometry as vg
    from vision_detect import PrintGeometry
    from printer_ops.object_selection import parse_selection

    geo = PrintGeometry(
        vg.bundled_calibration("Snapmaker U1"), scene=False, growth=False
    )
    watcher = Mock()
    watcher.update.return_value = []
    geo.scene = watcher
    for excluded in ([], ["A"], ["A"], []):
        sel = parse_selection(raw(excluded))
        geo.update(
            np.full((270, 480, 3), 100, np.uint8),
            V.PrintContext("one.gcode", 4, 50, 50, sel.active_polygons, selection=sel),
            10,
        )
    assert watcher.reset.call_count == 3


def test_all_skipped_does_not_run_missing_part_detectors():
    import numpy as np
    import vision_geometry as vg
    from vision_detect import PrintGeometry
    from printer_ops.object_selection import parse_selection

    geo = PrintGeometry(
        vg.bundled_calibration("Snapmaker U1"), scene=False, growth=False
    )
    watcher = Mock()
    watcher.update.return_value = []
    geo.scene = watcher
    sel = parse_selection(raw(["A", "B"]))
    roi, findings = geo.update(
        np.full((270, 480, 3), 100, np.uint8),
        V.PrintContext("one.gcode", 4, 50, 50, (), selection=sel),
        10,
    )
    assert not findings and roi.any()
    watcher.update.assert_not_called()


def test_presence_mask_ignores_skipped_but_not_active_loss_or_spill():
    import numpy as np
    from vision_exclusions import trim_presence

    region = np.ones((20, 20), bool)
    fp = np.zeros_like(region)
    fp[2:6, 2:6] = 1
    fp[12:16, 12:16] = 1
    ignored = np.zeros_like(region)
    ignored[1:7, 1:7] = 1
    changed = fp.copy()
    changed[2:6, 2:6] = 0
    current, expected, area = trim_presence(changed, fp, region, ignored)
    from bed_part import footprint_numbers

    assert footprint_numbers(current, expected)["overlap"] == 1
    current[12:16, 12:16] = 0
    assert footprint_numbers(current, expected)["overlap"] == 0
    current[18, 18] = 1
    assert current[18, 18]  # not silenced outside the skipped footprint


def test_job_camera_selection_change_archives_stale_mask(tmp_path):
    from printer_ops.jobwatch import JobConfig, Observation
    from printer_ops.jobwatch_run import CameraCheck

    calls = []

    def tool(argv):
        calls.append(argv)
        return {"status": "ok", "changed": 0.1, "blob_px": 1000}

    c = CameraCheck("u1", tmp_path, tool, JobConfig())
    for i, excluded in enumerate(([], ["A"], ["A"])):
        o = Observation(float(i), "printing", "one.gcode", z=4)
        o.extra["object_selection"] = raw(excluded)
        result = c.reading(b"frame" + bytes([i]), o)
        if i == 1:
            assert "relearn" in result.numbers
        elif i == 2:
            assert "relearn" not in result.numbers
        (tmp_path / "footprint.png").write_bytes(b"old footprint")
    assert "--object-context" in calls[1]
    assert "--footprint" not in calls[1]
    assert "--footprint" in calls[2]


def test_job_poll_queries_exclusion_payload():
    from printer_ops.jobwatch_sources import query_string

    s = query_string(["print_stats", "toolhead", "exclude_object"])
    assert "exclude_object" in s and "excluded_objects" in s


def test_nonlocal_model_cannot_blame_skipped_parts_but_keeps_spaghetti():
    import numpy as np
    from types import SimpleNamespace
    from vision_model import ModelTier, ModelConfig
    from printer_ops.object_selection import parse_selection

    scorer = SimpleNamespace(
        head=None,
        device="cpu",
        score_bgr=lambda _: {"spaghetti": 0.9, "part_detached": 0.9, "empty_bed": 0.9},
    )
    tier = ModelTier(
        scorer,
        ModelConfig(
            confirm=1,
            every_s=10,
            thresholds={"spaghetti": 0.5, "part_detached": 0.5, "empty_bed": 0.5},
        ),
    )
    img = np.full((64, 64, 3), 100, np.uint8)
    ctx = V.PrintContext("job.gcode", 20, 0, 0)
    assert len(tier.update(img, ctx, 100)) == 3
    sel = parse_selection(raw(["A"]))
    ctx = replace(ctx, objects=sel.active_polygons, selection=sel)
    assert [f.kind for f in tier.update(img, ctx, 101)] == ["vision_model_spaghetti"]


def test_quality_only_scores_nonexcluded_regions(monkeypatch):
    import numpy as np
    import vision_geometry as vg
    import print_quality as PQ
    import bed_state as BS
    from types import SimpleNamespace
    from printer_ops.quality import QualityConfig
    from vision_quality import QualityTier
    from printer_ops.object_selection import parse_selection
    from vision_exclusions import ignored_mask

    cam = vg.bundled_calibration("Snapmaker U1")
    sel = parse_selection(raw(["A"]))
    shape = (270, 480)
    monkeypatch.setattr(PQ, "prepare", lambda x: x)
    monkeypatch.setattr(PQ, "device_region", lambda *a: np.ones(shape, bool))
    monkeypatch.setattr(PQ, "shrink", lambda x: x)
    monkeypatch.setattr(BS, "camera_model", lambda *a: cam)
    monkeypatch.setattr(BS, "bed_config", lambda *a: None)
    seen = []
    monkeypatch.setattr(
        PQ,
        "measure",
        lambda img, region, label: (seen.append(region) or {"status": "blind"}, None),
    )
    tier = QualityTier(SimpleNamespace(name="u1"), QualityConfig())
    tier.update(
        np.full((*shape, 3), 100, np.uint8),
        V.PrintContext("one.gcode", 4, 0, 0, sel.active_polygons, selection=sel),
        100,
    )
    mask = ignored_mask(sel, cam, 4, shape)
    assert seen and mask.any() and not seen[0][mask > 0].any()


def test_object_context_is_bound_to_exact_frame_and_job(tmp_path, monkeypatch):
    import bed_part
    from printer_ops import devices

    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"test frame")
    context = tmp_path / "context.json"
    context.write_text(
        json.dumps(
            {
                "filename": "other.gcode",
                "frame_sha256": "wrong",
                "selection": raw(["A"]),
            }
        )
    )
    monkeypatch.setattr(devices, "get_device", lambda _: None)
    args = bed_part.build_parser().parse_args(
        [
            "check",
            "u1",
            "--frame",
            str(frame),
            "--z",
            "4",
            "--select",
            "--object-context",
            str(context),
            "--job",
            "actual.gcode",
        ]
    )
    assert bed_part.run_check(args)["status"] == "blind"


def test_job_quality_passes_selection_and_resets_old_baseline(tmp_path):
    from printer_ops.jobwatch_quality import QualityWatch
    from printer_ops.jobwatch import JobConfig, Observation
    from printer_ops.quality import QualityConfig

    calls = []

    def tool(argv):
        calls.append(argv)
        return {"status": "blind", "reason": "test only"}

    watcher = QualityWatch(
        "u1", tmp_path, tool, QualityConfig(), JobConfig(), "job.gcode"
    )
    o = Observation(100, "printing", "job.gcode", layer=5, z=2)
    o.extra["object_selection"] = raw()
    watcher.check(b"photo1", o)
    before = watcher.judge
    o.now = 101
    o.extra["object_selection"] = raw(["A"])
    watcher.check(b"photo2", o)
    assert watcher.judge is not before
    assert len(calls) == 2 and "--object-context" in calls[1]
    doc = json.loads((tmp_path / "quality-object-context.json").read_text())
    assert doc["selection"]["excluded_objects"] == ["A"]


def test_quality_pixel_tool_obeys_skips(monkeypatch):
    import numpy as np
    import vision_geometry as vg
    import print_quality as PQ
    import bed_state as BS
    from printer_ops import devices
    from types import SimpleNamespace
    from printer_ops.object_selection import parse_selection
    from vision_exclusions import ignored_mask

    cam = vg.bundled_calibration("Snapmaker U1")
    shape = (270, 480)
    image = np.full((*shape, 3), 100, np.uint8)
    got = []
    monkeypatch.setattr(PQ, "decode", lambda b: image)
    monkeypatch.setattr(
        PQ, "plate_region", lambda *a: (np.ones(shape, bool), "fixture")
    )
    monkeypatch.setattr(PQ, "shrink", lambda x: x)
    monkeypatch.setattr(BS, "camera_model", lambda *a: cam)
    monkeypatch.setattr(BS, "bed_config", lambda *a: None)
    monkeypatch.setattr(devices, "get_device", lambda _: SimpleNamespace(name="u1"))
    monkeypatch.setattr(
        PQ,
        "measure",
        lambda img, region, label: (got.append(region) or {"status": "blind"}, None),
    )
    PQ.quality_numbers(b"photo", name="u1", z=4, object_selection=raw(["A"]))
    ignored = ignored_mask(parse_selection(raw(["A"])), cam, 4, shape)
    assert got and not got[0][ignored > 0].any()


def test_record_replay_preserves_skip_intent_and_resets_between_jobs(tmp_path):
    from types import SimpleNamespace
    import vision_detect as D
    from printer_ops.object_selection import parse_selection

    sel = parse_selection(raw(["A"]))
    ctx = V.PrintContext("first.gcode", 4, 0, 0, sel.active_polygons, selection=sel)
    with (tmp_path / "meta.jsonl").open("w") as meta:
        old = D._record_frame(
            tmp_path, meta, SimpleNamespace(ts=1000, jpeg=b"one"), ctx, "printing", None
        )
        ctx = V.PrintContext(
            "second.gcode", 4, 0, 0, parse_selection(raw()).active_polygons
        )
        D._record_frame(
            tmp_path, meta, SimpleNamespace(ts=1001, jpeg=b"two"), ctx, "printing", old
        )
    replay = list(D.load_replay(tmp_path).values())
    assert replay[0][0].selection == sel
    assert replay[1][0].selection is None
