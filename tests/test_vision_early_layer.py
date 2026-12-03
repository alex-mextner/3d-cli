"""Early uncertainty survives a short first-layer phase and never claims detachment."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from printer_ops.vision import Frame, FrameScore, PrintContext, VisionMonitor

FILE = "small-fast-part.gcode"
KIND = "vision_early_layer_unverified"


def monitor(evidence: Path | None = None) -> VisionMonitor:
    value = VisionMonitor(
        "test-printer", lambda _: FrameScore(0.0, q=0.0), evidence_dir=evidence
    )
    value.set_job("printing", FILE, 0.01, now=1000.0)
    return value


def step(
    value: VisionMonitor,
    index: int,
    z: float,
    filament: float,
    *,
    present: bool | None = False,
    raw: bytes | None = None,
) -> list[Any]:
    quality = {
        "status": "ok",
        "state": "absent" if present is False else "learning",
        "presence_observed": present,
        "first_layer_z": 0.8,
        "presence_basis": "assumed_above_first_layers"
        if present is None
        else "first_layer_comparison",
    }
    value.score = lambda _: FrameScore(0.0, q=0.0, quality=quality)
    value.context = PrintContext(FILE, z, 100.0, 100.0)
    value.filament_used = filament
    return value.step(Frame(1000.0 + index * 10, raw or f"raw:{index}".encode(), None))[
        1
    ]


def test_fast_first_layer_unverified_escalates_after_phase_end_and_retains_zero_scores(
    tmp_path: Path,
) -> None:
    value = monitor(tmp_path)
    events = []
    for index, z in enumerate((0.2, 0.4, 0.8, 1.0, 1.2, 1.4, 1.6, 1.8)):
        events += step(
            value, index, z, index * 2.0, present=False if z <= 0.8 else None
        )
    alerts = [event for event in events if event.kind == KIND]
    assert len(alerts) == 1
    assert (
        alerts[0].ts == 1030.0
    )  # first three active captures span 20 s; phase ended already
    assert alerts[0].severity == "warning"
    assert alerts[0].data["confirmation"] == "unresolved"
    assert not any(event.severity == "critical" for event in events)
    rows = [
        json.loads(line)
        for index in tmp_path.rglob("meta.jsonl")
        for line in index.read_text().splitlines()
    ]
    assert (
        len(rows) == 8
    )  # also keeps p=0 candidate/held frames beyond six warm-up baselines
    assert all(row["score"]["p"] == row["score"]["q"] == 0.0 for row in rows)
    assert rows[-1]["early_layer_review"]["pending"] is True
    assert rows[-1]["quality"]["presence_basis"] == "assumed_above_first_layers"


def test_no_extrusion_or_repeated_camera_bytes_cannot_confirm_early_uncertainty() -> (
    None
):
    stationary, duplicate = monitor(), monitor()
    events = []
    for index in range(6):
        events += step(stationary, index, 0.4, 0.0)
        events += step(duplicate, index, 0.4, float(index), raw=b"same camera bytes")
    assert not any(event.kind == KIND for event in events)


def test_measured_presence_clears_early_uncertainty_but_assumption_does_not() -> None:
    value = monitor()
    events = step(value, 0, 0.2, 0.0) + step(value, 1, 0.4, 1.0)
    events += step(value, 2, 0.6, 2.0, present=True)
    for index in range(3, 7):
        events += step(value, index, 1.0, float(index), present=None)
    assert not any(event.kind == KIND for event in events)


def test_omp_resolution_is_bound_to_the_current_observation_segment(
    tmp_path: Path,
) -> None:
    value = monitor(tmp_path)
    events = []
    for index in range(4):
        events += step(value, index, 0.4, float(index))
    assert any(event.kind == KIND for event in events)
    segment = value.observed_job_id
    assert segment is not None
    assert value.resolve_early_review("previous-segment") is False
    assert value.resolve_early_review(segment) is True
    events = step(value, 4, 1.0, 4.0, present=None)
    assert not any(event.kind == KIND for event in events)
    assert value.review_clear_at == 1040.0


def test_frame_scorer_exposes_actual_quality_observation() -> None:
    from vision_detect import FrameScorer

    class Detector:
        def score_bgr(self, image: Any) -> FrameScore:
            return FrameScore(0.0)

    class Quality:
        def update(self, image: Any, context: Any, now: float) -> list[Any]:
            return []

        def observation(self) -> dict[str, Any]:
            return {
                "status": "blind",
                "presence_basis": "visibility_unavailable",
                "first_layer_z": 0.8,
            }

    scorer = FrameScorer(cast(Any, Detector()), quality=Quality())
    assert scorer.score_bgr(cast(Any, None)).quality == Quality().observation()


def test_pending_or_absent_quality_never_reports_detector_clear() -> None:
    value = monitor()
    for index in range(3):
        step(value, index, 0.4, float(index))
        assert value.review_clear_at is None
        assert value.review_clear_sha256 is None


def test_clear_material_proof_requires_actual_presence_and_resets_next_frame() -> None:
    value = monitor()
    step(value, 0, 0.2, 0.0)
    assert value.review_clear_material_verified is False
    step(value, 1, 0.4, 1.0, present=True)
    assert value.review_clear_at == 1010.0
    assert value.review_clear_material_verified is True
    step(value, 2, 1.0, 2.0, present=None)
    assert value.review_clear_at == 1020.0
    assert value.review_clear_material_verified is False


def test_unverified_first_reference_cannot_clear_and_keeps_early_review() -> None:
    value = monitor()
    quality = {
        "status": "ok",
        "state": "absent",
        "presence_observed": None,
        "presence_basis": "first_layer_baseline",
        "first_layer_z": 0.8,
    }
    value.score = lambda _: FrameScore(0.0, q=0.0, quality=quality)
    value.context = PrintContext(FILE, 0.2, 100.0, 100.0)
    value.filament_used = 0.0
    value.step(
        Frame(1000.0, b"initial reference already containing unknown material", None)
    )
    assert value.review_clear_at is None
    events = []
    for index in range(1, 4):
        events += step(value, index, 0.4, float(index), present=False)
    assert len([event for event in events if event.kind == KIND]) == 1
    assert not any(event.severity == "critical" for event in events)


def test_adopted_midprint_unknown_material_is_reviewed_without_claiming_failure() -> None:
    value = monitor()
    events = []
    for index in range(4):
        events += step(value, index, 2.0 + index * 0.2, float(index), present=None)
    alerts = [event for event in events if event.kind == KIND]
    assert len(alerts) == 1
    assert alerts[0].severity == "warning"
    assert alerts[0].data["confirmation"] == "unresolved"
    assert value.review_clear_at is None
    assert not any(event.severity == "critical" for event in events)
