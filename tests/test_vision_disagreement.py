"""Detector disagreement must be reviewable without promoting unverified pixels to a pause.

The incident replay uses logged model scores and timestamps with distinct synthetic frame bytes.
It simulates event policy under that distinct-frame assumption; original JPEG uniqueness and
model inference cannot be replayed because raw incident frames were not retained.
No model, network, real printer or persistent user state is accessed.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from printer_ops.vision import Box, Frame, FrameScore, VisionMonitor

FIXTURE = Path(__file__).parent / "data/vision/k1_20261117_failed_print_scores.json"


def replay(
    values: list[tuple[float, float]],
    *,
    start: float = 1000.0,
    timestamps: list[float] | None = None,
) -> list[Any]:
    """Replay scores with synthetic distinct bytes, not an archived camera sequence."""
    scores = iter(values)

    def score(_jpeg: bytes) -> FrameScore:
        raw, verified = next(scores)
        return FrameScore(raw, q=verified)

    monitor = VisionMonitor("test-printer", score)
    monitor.set_job("printing", "part.gcode", now=start)
    return [
        event
        for i in range(len(values))
        for event in monitor.step(
            Frame(
                timestamps[i] if timestamps else start + i * 10, str(i).encode(), None
            )
        )[1]
    ]


def test_k1_recorded_failure_requires_review_before_end_without_unverified_critical() -> (
    None
):
    incident = json.loads(FIXTURE.read_text())
    rows = incident["scores"]
    start = datetime.fromisoformat(rows[0]["ts"]).timestamp()
    events = replay(
        [(r["p"], r["q"]) for r in rows],
        start=start,
        timestamps=[datetime.fromisoformat(r["ts"]).timestamp() for r in rows],
    )
    disagreements = [e for e in events if e.kind == "vision_detector_disagreement"]
    assert disagreements, (
        "K1 failure was silently vetoed instead of requiring independent review"
    )
    assert (
        disagreements[0].ts
        < datetime.fromisoformat("2026-11-17T23:59:00+01:00").timestamp()
    )
    assert all(e.severity == "warning" for e in disagreements)
    assert all(e.data["review_required"] is True for e in disagreements)
    assert not any(e.severity == "critical" for e in events)


def test_known_u1_texture_scores_remain_info_only() -> None:
    # Existing U1 speckled-wall regression from test_vision_verify: raw about 1,
    # verified 0.05. This is a policy negative, not a new measured image FPR.
    events = replay([(0.0, 0.0)] * 10 + [(1.0, 0.05)] * 30)
    assert [(e.kind, e.severity) for e in events] == [
        ("vision_spaghetti_vetoed", "info")
    ]
    assert "probably texture, not a failure" not in events[0].text


def test_strong_but_transient_disagreement_does_not_request_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from printer_ops.vision_disagreement import DisagreementTracker

    original = DisagreementTracker.update
    qualifying = []

    def observe(tracker: Any, **kwargs: Any) -> bool:
        qualifying.append(kwargs["qualifying"])
        return original(tracker, **kwargs)

    monkeypatch.setattr(DisagreementTracker, "update", observe)
    events = replay([(0.0, 0.0)] * 20 + [(20.0, 0.05)] * 2 + [(0.0, 0.0)] * 20)
    assert sum(qualifying) == 2, (
        "the transient must reach the real disagreement debounce"
    )
    assert not any(e.kind == "vision_detector_disagreement" for e in events)


def test_repeated_camera_bytes_cannot_confirm_disagreement() -> None:
    monitor = VisionMonitor("test-printer", lambda _: FrameScore(5.0, q=0.01))
    monitor.set_job("printing", "part.gcode")
    events = [
        e
        for i in range(12)
        for e in monitor.step(Frame(1000 + i * 10, b"same", None))[1]
    ]
    assert not any(e.kind == "vision_detector_disagreement" for e in events)


def test_evidence_retains_exact_raw_jpeg_alongside_existing_overlay(
    tmp_path: Path,
) -> None:
    original = b"original camera JPEG"
    overlay = b"annotated image"
    monitor = VisionMonitor(
        "test-printer",
        lambda _: FrameScore(5.0, [Box(0, 0, 1, 1, 0.8)], q=3.0),
        annotate=lambda _jpeg, _score: overlay,
        evidence_dir=tmp_path,
    )
    monitor.set_job("printing", "part.gcode")
    events = [
        e
        for i in range(15)
        for e in monitor.step(Frame(1000 + i * 10, original, None))[1]
    ]
    event = next(e for e in events if e.kind == "vision_spaghetti")
    assert Path(event.data["raw_frame"]).read_bytes() == original
    assert Path(event.data["frame"]).read_bytes() == overlay
    assert Path(event.data["raw_frame"]) != Path(event.data["frame"])


@pytest.mark.parametrize(
    "frames, expected",
    [
        ([(0, b"a"), (30, b"b")], False),
        ([(0, b"a"), (15, b"b"), (30, b"c")], True),
    ],
)
def test_disagreement_requires_three_distinct_frames_and_thirty_seconds(
    frames: list[tuple[int, bytes]],
    expected: bool,
) -> None:
    from printer_ops.vision_disagreement import DisagreementTracker

    tracker = DisagreementTracker()
    observations = [
        tracker.update(qualifying=True, now=timestamp, jpeg=jpeg)
        for timestamp, jpeg in frames
    ]
    assert not any(observations[:-1])
    assert observations[-1] is expected
    assert not tracker.update(qualifying=False, now=40, jpeg=b"e")
    assert not tracker.update(qualifying=True, now=50, jpeg=b"f")


def test_confirmed_spaghetti_is_not_called_detector_disagreement() -> None:
    # The low ratio qualifies independently; the verified CRITICAL level must exclude review.
    events = replay([(0.0, 0.0)] * 10 + [(20.0, 5.0)] * 12)
    assert any(e.severity == "critical" for e in events)
    assert not any(e.kind == "vision_detector_disagreement" for e in events)


def test_disagreement_does_not_carry_over_to_a_different_print() -> None:
    from printer_ops.vision import FailureTracker, TrackerParams

    # Expose the job boundary without a separate score warmup masking stale disagreement.
    monitor = VisionMonitor(
        "test-printer",
        lambda _: FrameScore(5.0, q=0.01),
        raw_tracker=FailureTracker(TrackerParams(ewm_span=1, warmup=0)),
    )
    monitor.set_job("printing", "first.gcode")
    before = [
        e
        for i in range(4)
        for e in monitor.step(Frame(1000 + i * 10, str(i).encode(), None))[1]
    ]
    assert any(e.kind == "vision_detector_disagreement" for e in before)
    monitor.set_job("printing", "second.gcode")
    after = [
        e
        for i in range(4)
        for e in monitor.step(Frame(1040 + i * 10, f"new-{i}".encode(), None))[1]
        if e.kind == "vision_detector_disagreement"
    ]
    assert len(after) == 1 and after[0].ts == 1070


def test_dark_frames_do_not_accumulate_disagreement() -> None:
    monitor = VisionMonitor("test-printer", lambda _: FrameScore(5.0, luma=1.0, q=0.01))
    monitor.set_job("printing", "part.gcode")
    events = [
        e
        for i in range(15)
        for e in monitor.step(Frame(1000 + i * 10, str(i).encode(), None))[1]
    ]
    assert any(e.kind == "vision_camera_dark" for e in events)
    assert not any(e.kind == "vision_detector_disagreement" for e in events)


def test_freeze_after_initial_changes_cannot_finish_confirmation() -> None:
    from printer_ops.vision_disagreement import DisagreementTracker

    tracker = DisagreementTracker()
    for timestamp, jpeg in [(0, b"a"), (10, b"b"), (20, b"c"), (30, b"c")]:
        assert not tracker.update(qualifying=True, now=timestamp, jpeg=jpeg)
    assert tracker.update(qualifying=True, now=40, jpeg=b"d")


def test_confirmed_disagreement_requires_new_bytes_for_each_review_observation() -> (
    None
):
    from printer_ops.vision_disagreement import DisagreementTracker

    tracker = DisagreementTracker()
    for timestamp, jpeg in [(0, b"a"), (10, b"b"), (20, b"c")]:
        assert not tracker.update(qualifying=True, now=timestamp, jpeg=jpeg)
    assert tracker.update(qualifying=True, now=30, jpeg=b"d")
    assert not tracker.update(qualifying=True, now=40, jpeg=b"d")
    assert tracker.update(qualifying=True, now=50, jpeg=b"e")


def evidence_event(tmp_path: Path, camera: bytes) -> Any:
    monitor = VisionMonitor(
        "test-printer",
        lambda _: FrameScore(5.0, [Box(0, 0, 1, 1, 0.8)], q=3.0),
        annotate=lambda jpeg, _score: b"overlay:" + jpeg,
        evidence_dir=tmp_path,
    )
    monitor.set_job("printing", "part.gcode")
    events = [
        e
        for i in range(10)
        for e in monitor.step(Frame(1000 + i / 100, camera, None))[1]
    ]
    return next(e for e in events if e.kind == "vision_spaghetti")


def test_raw_frame_reaches_actual_subscriber_message_despite_long_score_payload(
    tmp_path: Path,
) -> None:
    from printer_ops.subscriptions import alert_text

    event = evidence_event(tmp_path, b"camera JPEG")
    event.data["boxes"] = [{"long": "x" * 100}] * 20
    message = alert_text([event], "Test", [])
    assert event.data["raw_frame"] in message
    assert event.data["frame"] in message


def test_same_second_evidence_does_not_overwrite_an_earlier_event(
    tmp_path: Path,
) -> None:
    first = evidence_event(tmp_path, b"first camera JPEG")
    second = evidence_event(tmp_path, b"second camera JPEG")
    assert first.data["frame"] != second.data["frame"]
    assert first.data["raw_frame"] != second.data["raw_frame"]
    assert Path(first.data["raw_frame"]).read_bytes() == b"first camera JPEG"
    assert Path(first.data["frame"]).read_bytes() == b"overlay:first camera JPEG"


def test_failed_raw_publication_preserves_alarm_without_broken_paths(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    replace = os.replace

    def fail_raw(source: Any, destination: Any) -> None:
        if str(destination).endswith(".raw.jpg"):
            raise OSError("simulated disk publication error")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_raw)
    event = evidence_event(tmp_path, b"camera JPEG")
    assert event.kind == "vision_spaghetti"
    assert "evidence_error" in event.data
    assert not any(k in event.data for k in ("frame", "frames", "raw_frame"))
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


@pytest.mark.parametrize("prior_frames", [2, 4])
def test_status_outage_restarts_disagreement_confirmation(
    tmp_path: Path,
    prior_frames: int,
) -> None:
    from test_printer_vision_cycle import Rig

    values = iter([0.0] * 6 + [10.0] * 20)
    rig = Rig(
        tmp_path / str(prior_frames), score=lambda _: FrameScore(next(values), q=0.01)
    )
    rig.print_file()
    for _ in range(6):
        rig.tick()
    before = [e for _ in range(prior_frames) for e in rig.tick().events]
    assert any(e.kind == "vision_detector_disagreement" for e in before) == (
        prior_frames == 4
    )
    rig.printer.down = True
    outage = rig.tick()
    assert not outage.reachable and outage.frame is None

    rig.printer.down = False
    returned = rig.tick(60)
    assert (
        not returned.new_print
    )  # Same job: the ordinary tracker and baseline survive.
    assert not any(e.kind == "vision_detector_disagreement" for e in returned.events)
    for _ in range(2):
        assert not any(
            e.kind == "vision_detector_disagreement" for e in rig.tick().events
        )
    reviewed = rig.tick()
    assert [e.kind for e in reviewed.events] == ["vision_detector_disagreement"]
    assert reviewed.events[0].severity == "warning"
    assert rig.printer.pauses == 0 and rig.resets == 1


@pytest.mark.parametrize(
    "failed_kind", ["vision_spaghetti", "vision_detector_disagreement"]
)
def test_events_on_same_frame_do_not_share_evidence_failure_or_paths(
    tmp_path: Path,
    monkeypatch: Any,
    failed_kind: str,
) -> None:
    values = iter([(0.0, 0.0)] * 6 + [(20.0, 0.01)] * 3 + [(20.0, 5.9)])

    def score(_jpeg: bytes) -> FrameScore:
        raw, verified = next(values)
        return FrameScore(raw, q=verified)

    monitor = VisionMonitor("test-printer", score, evidence_dir=tmp_path / failed_kind)
    monitor.set_job("printing", "part.gcode")
    save = monitor._save

    def selective_failure(kind: str, frame: Frame, result: FrameScore | None) -> Path:
        if kind == failed_kind:
            raise OSError("simulated storage error")
        return save(kind, frame, result)

    monkeypatch.setattr(monitor, "_save", selective_failure)
    for i in range(10):
        _, events = monitor.step(Frame(1000 + i * 10, str(i).encode(), None))
    by_kind = {e.kind: e for e in events}
    assert set(by_kind) == {
        "vision_spaghetti",
        "vision_detector_disagreement",
        "vision_evidence_unavailable",
    }
    failed = by_kind[failed_kind]
    successful = next(e for e in events if e.kind != failed_kind)
    assert "evidence_error" in failed.data
    assert not any(k in failed.data for k in ("frame", "frames", "raw_frame"))
    assert "evidence_error" not in successful.data
    assert successful.data["frames"] == [successful.data["raw_frame"]]
    assert Path(successful.data["raw_frame"]).read_bytes() == b"9"
