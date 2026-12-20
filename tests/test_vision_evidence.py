from __future__ import annotations
import pytest
from typing import Any, cast
from printer_ops.vision import Frame, FrameScore, VisionMonitor, WARNING, CRITICAL
from printer_ops.base import PRINTING


def running(score: FrameScore) -> VisionMonitor:
    mon = VisionMonitor("fixture", lambda _: score)
    mon.set_job(PRINTING, "fixture.gcode", now=100)
    return mon


def test_duplicate_jpeg_never_accumulates_failure_confirmation() -> None:
    mon = running(FrameScore(p=5, q=5, luma=100))
    events = []
    for n in range(10):
        _, ev = mon.step(Frame(100 + n * 10, b"same", 100), now=100 + n * 10)
        events += ev
    assert not any(e.kind == "vision_spaghetti" for e in events)
    assert mon.tracker.frames <= 1


def test_dark_frames_never_accumulate_spaghetti_or_quality_findings() -> None:
    mon = running(FrameScore(p=5, q=5, luma=0))
    events = []
    for n in range(10):
        _, ev = mon.step(Frame(100 + n * 10, str(n).encode(), 100 + n * 10))
        events += ev
    assert mon.tracker.frames == 0
    assert not any(e.kind == "vision_spaghetti" for e in events)
    assert any(e.kind == "vision_camera_dark" for e in events)


def test_strong_verified_distinct_frames_warn_before_ema_warmup() -> None:
    mon = running(FrameScore(p=3, q=2, luma=100))
    events = []
    for n in range(2):
        _, ev = mon.step(Frame(100 + n * 10, str(n).encode(), 100 + n * 10))
        events += ev
    fast = [e for e in events if e.kind == "vision_spaghetti_fast"]
    assert len(fast) == 1 and fast[0].severity == WARNING
    assert not any(e.severity == CRITICAL for e in events)


@pytest.mark.parametrize("q", [None, 0.0, 0.4])
def test_raw_or_weak_scores_never_enter_fast_channel(q: float | None) -> None:
    mon = running(FrameScore(p=3, q=q, luma=100))
    got = []
    for n in range(2):
        got.extend(mon.step(Frame(100 + n * 10, str(n).encode(), 100 + n * 10))[1])
    assert not any(e.kind == "vision_spaghetti_fast" for e in got)


def test_old_modified_timestamp_cannot_supply_fresh_evidence() -> None:
    mon = running(FrameScore(p=5, q=5, luma=100))
    events = []
    for n in range(10):
        events += mon.step(Frame(100 + n * 10, str(n).encode(), 0))[1]
    assert mon.tracker.frames == 0
    assert not any("spaghetti" in e.kind for e in events)


def test_dark_image_is_rejected_before_inference_or_adaptive_reference_updates() -> (
    None
):
    import numpy as np
    from vision_detect import FrameScorer

    class Never:
        def score_bgr(self, image):
            raise AssertionError("expensive inference on blind frame")

        def update(self, *args):
            raise AssertionError("dark frame poisoned adaptive reference")

    scorer = FrameScorer(cast(Any, Never()), fixed_bed=Never(), quality=Never())
    score = scorer.score_bgr(np.zeros((32, 32, 3), np.uint8))
    assert score.luma == 0 and not score.findings


def test_fast_path_ignores_replayed_old_jpeg_and_resets_after_long_gap() -> None:
    from printer_ops.vision_evidence import FastEvidence

    f = FastEvidence()
    assert not f.update(1, 100.0, 2.0)
    assert not f.update(1, 110.0, 2.0)
    assert not f.update(2, 160.0, 2.0)
    assert f.update(3, 170.0, 2.0)
    f.reset()
    assert not f.update(4, 180.0, 2.0)


def test_two_cached_images_loop_cannot_create_independent_confirmations() -> None:
    mon = running(FrameScore(p=5, q=5, luma=100))
    events = []
    for n in range(12):
        events += mon.step(Frame(100 + n * 10, str(n % 2).encode(), 100 + n * 10))[1]
    assert mon.tracker.frames <= 2
    assert not any(e.kind == "vision_spaghetti" for e in events)


def test_timestamp_blindness_is_reported_once_not_silently_treated_as_ok() -> None:
    mon = running(FrameScore(p=5, q=5, luma=100))
    events = []
    for n in range(4):
        events += mon.step(Frame(100 + n * 10, str(n).encode(), 0))[1]
    assert len([e for e in events if e.kind == "vision_camera_timestamp"]) == 1
