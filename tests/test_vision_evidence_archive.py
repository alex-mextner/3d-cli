"""Saved suspicious frames remain usable without notification edge delivery."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from printer_ops.vision import Box, Frame, FrameScore, PrintContext, VisionMonitor


def monitor_at(path: Path) -> VisionMonitor:
    monitor = VisionMonitor(
        "test-printer",
        lambda _: FrameScore(5.0, [Box(0, 0, 1, 1, 0.8)], q=0.01),
        annotate=lambda raw, _: b"overlay:" + raw,
        evidence_dir=path,
    )
    monitor.set_job("printing", "part.gcode", 0.1, now=1000.0)
    return monitor


def observations(monitor: VisionMonitor, count: int = 12) -> list[Any]:
    return [
        event
        for i in range(count)
        for event in monitor.step(
            Frame(1000 + i * 10, f"raw:{i}".encode(), 999 + i * 10)
        )[1]
    ]


def test_distinct_suspicious_frames_survive_after_the_first_veto(
    tmp_path: Path,
) -> None:
    monitor = monitor_at(tmp_path)
    events = observations(monitor)
    assert any(event.kind == "vision_spaghetti_vetoed" for event in events)
    saved = [path.read_bytes() for path in tmp_path.rglob("*.raw.jpg")]
    assert len(saved) == 12
    assert set(saved) == {f"raw:{i}".encode() for i in range(12)}


def test_event_manifest_keeps_capture_context_scores_and_hashes(tmp_path: Path) -> None:
    monitor = monitor_at(tmp_path)
    monitor.context = PrintContext(
        "part.gcode", 4.28, 12.5, 20.0, (((0.0, 0.0), (2.0, 3.0)),)
    )
    monitor.evidence_pipeline = {"detector": {"sha256": "test-model-sha"}}
    events = observations(monitor)
    event = next(event for event in events if event.kind == "vision_spaghetti_vetoed")
    assert "evidence_manifest" in event.data
    manifest = json.loads(Path(event.data["evidence_manifest"]).read_text())
    raw = Path(event.data["raw_frame"]).read_bytes()
    assert manifest["raw_sha256"] == hashlib.sha256(raw).hexdigest()
    assert manifest["captured_at"] == event.ts
    assert manifest["source_modified"] == event.ts - 1
    assert manifest["printer"] == "test-printer"
    assert manifest["file"] == "part.gcode"
    assert manifest["state"] == "printing"
    assert manifest["z"] == 4.28
    assert manifest["objects"] == [[[0.0, 0.0], [2.0, 3.0]]]
    assert manifest["score"]["p"] == 5.0 and manifest["score"]["q"] == 0.01
    assert manifest["pipeline"]["detector"]["sha256"] == "test-model-sha"
    assert manifest["observed_started"] == 1000.0
    assert manifest["native_job_id"] is None
    assert manifest["sequence_complete"] is False
    assert Path(event.data["replay_dir"]) == Path(event.data["raw_frame"]).parent


def test_repeated_jpeg_does_not_fabricate_fresh_capture_or_new_image(
    tmp_path: Path,
) -> None:
    monitor = monitor_at(tmp_path)
    for i in range(10):
        _, events = monitor.step(Frame(1000 + i * 10, b"same", 999.0))
    raw = list(tmp_path.rglob("*.raw.jpg"))
    assert len(raw) == 1
    manifests = list(tmp_path.rglob("*.json"))
    assert manifests
    manifest = json.loads(manifests[0].read_text())
    assert manifest["captured_at"] == 1000.0
    assert manifest["last_observed_at"] == 1090.0
    assert manifest["observation_count"] == 10
    rows = [
        json.loads(line)
        for line in (raw[0].parent / "meta.jsonl").read_text().splitlines()
    ]
    assert len(rows) == 1 and rows[0]["t"] == 1000.0
    assert not any(event.kind == "vision_detector_disagreement" for event in events)


def test_same_filename_new_job_has_separate_replay_identity(tmp_path: Path) -> None:
    monitor = monitor_at(tmp_path)
    monitor.step(Frame(1000.0, b"same", None))
    monitor.set_job("complete", "part.gcode", now=1100.0)
    monitor.set_job("printing", "part.gcode", now=1200.0)
    monitor.step(Frame(1200.0, b"same", None))
    raw = list(tmp_path.rglob("*.raw.jpg"))
    assert len(raw) == 2
    assert raw[0].parent != raw[1].parent
    manifests = [
        json.loads(p.with_name(p.name.replace(".raw.jpg", ".json")).read_text())
        for p in raw
    ]
    assert {m["observed_started"] for m in manifests} == {1000.0, 1200.0}
    assert len({m["observed_job_id"] for m in manifests}) == 2


def test_existing_eval_uses_only_raw_indexed_captures_in_capture_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import vision_detect

    monitor = monitor_at(tmp_path)
    events = observations(monitor)
    event = next(event for event in events if event.kind == "vision_spaghetti_vetoed")
    assert "replay_dir" in event.data
    directory = Path(event.data["replay_dir"])
    # Pixel inference is outside this stdlib archive test. The real selection reads
    # files and verifies their hashes; the decoder simply exposes the selected bytes.
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(imread=lambda p: Path(p).read_bytes())
    )
    replayed = list(vision_detect.iter_frames(directory))
    assert [image for _name, image in replayed] == [
        f"raw:{i}".encode() for i in range(12)
    ]
    assert len(replayed) == 12


def test_existing_eval_refuses_modified_saved_raw_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import vision_detect
    from errors import InvalidArgument

    events = observations(monitor_at(tmp_path))
    event = next(event for event in events if event.kind == "vision_spaghetti_vetoed")
    assert "replay_dir" in event.data
    Path(event.data["raw_frame"]).write_bytes(b"changed after capture")
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(imread=lambda p: Path(p).read_bytes())
    )
    with pytest.raises(InvalidArgument, match="hash"):
        list(vision_detect.iter_frames(Path(event.data["replay_dir"])))


def test_cycle_passes_current_context_and_clears_it_after_poll_failure(
    tmp_path: Path,
) -> None:
    from printer_ops.base import PrinterCommError
    from test_printer_vision_cycle import FILE, Rig

    rig = Rig(tmp_path / "rig", score=lambda _: FrameScore(5.0, q=0.01))
    rig.monitor.evidence_dir = tmp_path / "evidence"
    current = PrintContext(FILE, 4.28, 12.5, 20.0)
    values = iter(
        [current, PrinterCommError("context unavailable", command="printer vision")]
    )

    class Tap:
        def poll(self) -> PrintContext:
            value = next(values)
            if isinstance(value, Exception):
                raise value
            return value

    rig.cycle.context_tap = Tap()
    rig.cycle.set_context = rig.contexts.append
    rig.print_file()
    rig.tick()
    rig.tick()
    rows = [
        json.loads(line)
        for p in (tmp_path / "evidence").rglob("meta.jsonl")
        for line in p.read_text().splitlines()
    ]
    assert len(rows) == 2
    assert rows[0]["z"] == 4.28
    assert rows[1]["z"] is None
    assert rows[1]["context_available"] is False


def test_monitor_warmup_keeps_six_distinct_baselines_without_creating_alerts(
    tmp_path: Path,
) -> None:
    monitor = monitor_at(tmp_path)
    monitor.score = lambda _: FrameScore(0.0, q=0.0)
    events = observations(monitor, count=10)
    assert not events
    raw = list(tmp_path.rglob("*.raw.jpg"))
    assert len(raw) == 6
    captures = [json.loads(p.read_text()) for p in tmp_path.rglob("*.json")]
    assert all(item["baseline_vs_suspicious"] == "monitor_warmup" for item in captures)
    assert all(item["score"]["p"] == 0.0 for item in captures)
    assert all(item["baseline_is_healthy_label"] is False for item in captures)


def test_two_monitor_process_segments_never_share_an_index(tmp_path: Path) -> None:
    first, second = monitor_at(tmp_path), monitor_at(tmp_path)
    first.step(Frame(1000.0, b"same", 999.0))
    second.step(Frame(1000.0, b"same", 999.0))
    raw = list(tmp_path.rglob("*.raw.jpg"))
    assert len(raw) == 2
    assert raw[0].parent != raw[1].parent
    assert all(
        len((p.parent / "meta.jsonl").read_text().splitlines()) == 1 for p in raw
    )


def test_eval_replays_capture_time_and_position_without_camera_calibration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import vision_detect

    raw = tmp_path / "one.raw.jpg"
    raw.write_bytes(b"saved camera input")
    row = {
        "evidence_version": 1,
        "frame": raw.name,
        "t": 1234.0,
        "raw_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
        "file": "part.gcode",
        "z": 4.28,
        "x": 12.5,
        "y": 20.0,
        "objects": [],
        "context_available": True,
    }
    (tmp_path / "meta.jsonl").write_text(json.dumps(row) + "\n")
    seen: list[tuple[float | None, float | None]] = []

    class Scorer:
        context: PrintContext | None = None
        now: float | None = None

        def reset_print(self) -> None:
            pass

        def score_bgr(self, image: bytes) -> FrameScore:
            assert image == b"saved camera input"
            seen.append((self.context.z if self.context else None, self.now))
            return FrameScore(0.0)

    monkeypatch.setattr(
        vision_detect, "_eval_sources", lambda args: [(tmp_path, "pos")]
    )
    monkeypatch.setattr(vision_detect, "_eval_camera_cfg", lambda args: (None, {}))
    monkeypatch.setattr(vision_detect, "build_scorer", lambda *args, **kwargs: Scorer())
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(imread=lambda p: Path(p).read_bytes())
    )
    args = argparse.Namespace(
        no_verify=False,
        scene=False,
        no_detach=False,
        every=1,
        warmup=6,
        lead_in=0,
        interval=10.0,
        model=False,
        json=True,
    )
    assert vision_detect.run_eval(args) == 0
    assert seen == [(4.28, 1234.0)]


@pytest.mark.parametrize("failure", ["annotation", "metadata"])
def test_optional_evidence_failure_cannot_suppress_a_critical_alarm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    import printer_ops.vision_evidence as evidence

    monitor = monitor_at(tmp_path)
    monitor.score = lambda _: FrameScore(20.0, [Box(0, 0, 1, 1, 0.9)], q=18.0)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"{failure} unavailable")

    if failure == "annotation":
        monitor.annotate = fail
    else:
        monkeypatch.setattr(evidence, "_write_json", fail)
    events = observations(monitor, count=10)
    critical = [
        e for e in events if e.kind == "vision_spaghetti" and e.severity == "critical"
    ]
    assert critical
    assert failure in critical[0].data["evidence_error"]
    assert not any(
        key in critical[0].data for key in ("frame", "raw_frame", "evidence_manifest")
    )


def test_evidence_error_is_saved_in_the_same_cycle_status(tmp_path: Path) -> None:
    from test_printer_vision_cycle import Rig

    rig = Rig(
        tmp_path / "rig",
        score=lambda _: FrameScore(5.0, [Box(0, 0, 1, 1, 0.9)], q=0.01),
    )
    rig.monitor.evidence_dir = tmp_path / "evidence"

    def fail(raw: bytes, score: FrameScore) -> bytes:
        raise RuntimeError("annotator unavailable")

    rig.monitor.annotate = fail
    rig.print_file()
    result = rig.tick()
    assert "annotator unavailable" in result.evidence_error
    assert rig.doc()["evidence_error"] == result.evidence_error
    assert rig.printer.pauses == 0


def test_review_clear_requires_new_visible_low_score_capture(tmp_path: Path) -> None:
    monitor = monitor_at(tmp_path)
    monitor.evidence_dir = None
    monitor.score = lambda _: FrameScore(0.0, q=0.0)
    monitor.step(Frame(1000.0, b"clear", None))
    assert monitor.review_clear_at == 1000.0
    assert monitor.review_clear_sha256 == hashlib.sha256(b"clear").hexdigest()
    monitor.step(Frame(1001.0, b"clear", None))
    assert monitor.review_clear_at is None
    monitor.score = lambda _: FrameScore(0.0, luma=0.0, q=0.0)
    monitor.step(Frame(1002.0, b"dark", None))
    assert monitor.review_clear_at is None
    monitor.step(None, now=1003.0)
    assert monitor.review_clear_at is None
    monitor.score = lambda _: FrameScore(0.0, q=0.0)
    monitor.step(Frame(1004.0, b"clear again", None))
    assert monitor.review_clear_at == 1004.0
    monitor.lost_contact(1005.0)
    assert monitor.review_clear_at is None
    assert monitor.review_clear_sha256 is None
    monitor.set_job("idle", None, now=1006.0)
    monitor.set_job("printing", "part.gcode", 0.0, now=1007.0)
    assert monitor.review_clear_at is None

    monitor.score = lambda _: FrameScore(20.0, q=0.01)
    for i in range(10):
        monitor.step(Frame(1010.0 + i * 10, f"bad:{i}".encode(), None))
    monitor.score = lambda _: FrameScore(0.0, q=0.0)
    monitor.step(Frame(1120.0, b"low but still active raw trend", None))
    assert monitor.review_clear_at is None


def test_duration_reset_same_filename_starts_new_cycle_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from printer_ops.base import PrinterStatus
    from test_printer_vision_cycle import Rig, FILE

    rig = Rig(tmp_path / "rig", score=lambda _: FrameScore(0.0, q=0.0))
    rig.monitor.evidence_dir = tmp_path / "evidence"
    duration = [300.0]
    monkeypatch.setattr(
        rig.printer,
        "status",
        lambda: PrinterStatus(
            "printing",
            "printing",
            FILE,
            0.2,
            raw={"print_stats": {"total_duration": duration[0]}},
        ),
    )
    assert rig.tick().new_print
    first = rig.monitor.observed_started
    assert first is not None
    duration[0] = 310.0
    assert not rig.tick().new_print
    duration[0] = 2.0
    assert rig.tick().new_print
    assert rig.monitor.observed_started is not None
    assert rig.monitor.observed_started > first
    manifests = [
        json.loads(p.read_text()) for p in (tmp_path / "evidence").rglob("*.json")
    ]
    assert len({m["observed_job_id"] for m in manifests}) == 2
    assert all(m["baseline_vs_suspicious"] == "monitor_warmup" for m in manifests)
    assert rig.resets == 2
    assert rig.printer.pauses == 0


@pytest.mark.parametrize("name", ["../outside.raw.jpg", "marked.jpg", "link.raw.jpg"])
def test_raw_replay_rejects_escaped_annotated_and_symlink_entries(
    tmp_path: Path,
    name: str,
) -> None:
    from errors import InvalidArgument
    from printer_ops.vision_evidence import replay_paths

    raw = tmp_path / "original.raw.jpg"
    raw.write_bytes(b"original camera capture")
    (tmp_path / "link.raw.jpg").symlink_to(raw)
    (tmp_path / "marked.jpg").write_bytes(b"marked pixels")
    row = {
        "evidence_version": 1,
        "frame": name,
        "raw_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
    }
    (tmp_path / "meta.jsonl").write_text(json.dumps(row) + "\n")
    with pytest.raises(InvalidArgument):
        replay_paths(tmp_path)
