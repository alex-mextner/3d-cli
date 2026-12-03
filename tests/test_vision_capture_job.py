"""Native capture identity precedes review; image timestamps cannot rebind a job."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from printer_ops.base import JobRecord
from printer_ops.vision import FrameScore
from test_printer_vision_cycle import FILE, T0, Rig


def rows(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for index in path.rglob("meta.jsonl")
        for line in index.read_text().splitlines()
    ]


def prepared(tmp_path: Path) -> Rig:
    rig = Rig(tmp_path / "rig", score=lambda _: FrameScore(0.0, q=0.0))
    rig.monitor.evidence_dir = tmp_path / "evidence"
    rig.cycle.bind_native_job = True
    rig.printer.record = JobRecord(FILE, "in_progress", T0 - 300.0, job_id="A")
    rig.print_file()
    return rig


def test_capture_native_identity_and_same_filename_reprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = prepared(tmp_path)
    history = rig.printer.history

    def timed_history(limit: int) -> list[JobRecord]:
        rig.clock.advance(2.0)
        return history(limit)

    monkeypatch.setattr(rig.printer, "history", timed_history)
    first = rig.tick()
    assert first.frame.ts > T0 + 10.0  # not the earlier cycle t0/status timestamp
    row = rows(tmp_path / "evidence")[0]
    assert row["native_job_id"] == "A"
    assert row["native_job_start"] == T0 - 300.0
    assert row["native_job_file"] == FILE
    assert row["native_binding_error"] is None
    proof = row["native_binding"]
    assert proof["method"] == "native_history_before_after"
    assert proof["before"]["job_id"] == proof["after"]["job_id"] == "A"
    assert (
        proof["before"]["checked_at"] <= first.frame.ts <= proof["after"]["checked_at"]
    )
    assert proof["captured_at"] == row["captured_at"]
    original_segment = rig.monitor.observed_job_id
    # Deliberately skewed native clock and unchanged filename/progress: identity decides.
    rig.printer.record = JobRecord(FILE, "in_progress", T0 - 60.0, job_id="B")
    assert rig.tick().new_print
    assert rig.monitor.observed_job_id != original_segment
    assert {r["native_job_id"] for r in rows(tmp_path / "evidence")} == {"A", "B"}
    assert rig.printer.pauses == 0


def test_capture_crossing_native_job_change_is_unbound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = prepared(tmp_path)
    grab = rig.camera.grab

    def switch_during_capture() -> Any:
        frame = grab()
        rig.printer.record = JobRecord(FILE, "in_progress", T0 - 60.0, job_id="B")
        return frame

    monkeypatch.setattr(rig.camera, "grab", switch_during_capture)
    result = rig.tick()
    row = rows(tmp_path / "evidence")[0]
    assert row["native_job_id"] is None
    assert "changed" in row["native_binding_error"]
    assert row["native_binding"]["before"]["job_id"] == "A"
    assert row["native_binding"]["after"]["job_id"] == "B"
    assert result.native_binding_error == row["native_binding_error"]
    assert rig.printer.pauses == 0


def test_native_history_failure_never_swallows_ordinary_critical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = prepared(tmp_path)
    rig.monitor.evidence_dir = None
    rig.monitor.score = lambda _: FrameScore(20.0, q=18.0)

    def unavailable(limit: int) -> Any:
        raise RuntimeError("native history unavailable")

    monkeypatch.setattr(rig.printer, "history", unavailable)
    events = []
    for _ in range(10):
        result = rig.tick()
        events.extend(result.events)
    assert any(
        e.kind == "vision_spaghetti" and e.severity == "critical" for e in events
    )
    assert "native history unavailable" in result.native_binding_error
    assert rig.printer.pauses == 0


def test_native_proof_survives_evidence_storage_failure(tmp_path: Path) -> None:
    from printer_ops.vision import TrackerParams
    from printer_ops.vision_capture_job import capture_binding_error

    rig = prepared(tmp_path)
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("occupied")
    rig.monitor.evidence_dir = blocked
    rig.monitor.score = lambda _: FrameScore(20.0, q=18.0)
    rig.monitor.tracker.params = TrackerParams(warmup=0)
    result = rig.tick()
    event = next(e for e in result.events if e.kind == "vision_spaghetti")
    assert event.severity == "critical"
    assert event.data["native_job_id"] == "A"
    assert event.data["evidence_error"]
    assert (
        capture_binding_error(
            event.data, event.data["frame_captured_at"], now=rig.clock()
        )
        is None
    )
    assert "frame" not in event.data


def test_shared_native_proof_rejects_a_future_after_observation() -> None:
    from printer_ops.vision_capture_job import (
        CaptureJob,
        binding_metadata,
        capture_binding_error,
    )

    before = CaptureJob("A", FILE, 10.0, 100.0)
    after = CaptureJob("A", FILE, 10.0, 102.0)
    proof = binding_metadata(before, after, 101.0)
    assert capture_binding_error(proof, 101.0, now=103.0) is None
    error = capture_binding_error(proof, 101.0, now=101.5)
    assert error is not None and "future" in error
