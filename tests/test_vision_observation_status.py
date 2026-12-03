"""Supervision reports observation limits separately from detector scores and worker liveness."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from printer_supervise_fakes import NOW, assess_status, beats, healthy
from test_vision_review_contract import Backend
from test_vision_review_runtime import Adapter, archive

from printer_ops.vision import FrameScore
from printer_ops.vision_review import VisionReviewer
from printer_ops.vision_status import VisionStatus, read_status


def test_zero_scores_with_unverified_extrusion_are_degraded_not_clear(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    writer = VisionStatus("recorded-k1", path)
    doc = writer.update(
        state="printing", filename="part.gcode", score=FrameScore(0.0, q=0.0),
        events=[], trend=0.0, camera_error=None, now=1000.0, supervising=True,
        early_layer={"pending": True, "confirmed": True, "resolved": False},
        review={"enabled": True, "state": "reviewed", "verdict": "UNRESOLVED",
                "decision_current": True, "filename": "part.gcode"},
    )
    assert doc["p"] == doc["q"] == 0.0
    assert doc["observability"] == "degraded"
    assert doc["material_verified"] is False
    assert doc["omp_review"]["verdict"] == "UNRESOLVED"
    assert read_status("recorded-k1", path) == doc


def test_running_units_with_unresolved_camera_are_not_reported_healthy(tmp_path: Path) -> None:
    state = beats(tmp_path)
    path = state / "vision" / "p1.json"
    doc = json.loads(path.read_text())
    doc.update(observability="degraded", observation_reason="Material is not visible; OMP UNRESOLVED",
               material_verified=False, p=0.0, q=0.0)
    path.write_text(json.dumps(doc))
    assessment = assess_status(tmp_path, healthy(status_text=f"printer=printing phase=active polled={int(NOW)}"))
    assert any(f.level == "warn" and "degraded" in f.text for f in assessment.findings)
    assert not any(f.text == "supervised" for f in assessment.findings)


@pytest.mark.parametrize("verdict", ["UNRESOLVED", "CLEAR"])
def test_reviewer_reports_actual_verdict_and_forgets_it_on_new_job(
    tmp_path: Path, verdict: str,
) -> None:
    adapter, backend, delivered = Adapter(), Backend(verdict), []
    reviewer = VisionReviewer(
        "k1se", adapter_factory=lambda: adapter, deliver=delivered.extend,
        model="anthropic/claude-sonnet-5-5", backend=backend,
        state_root=tmp_path / "state", clock=lambda: 1000.0,
    )
    event = archive(tmp_path)
    reviewer.observe([], state="printing", filename="part.gcode", observed_job_id="observed-1")
    reviewer.run_once(event)
    summary = reviewer.status()
    assert summary["enabled"] is True
    assert summary["verdict"] == verdict
    assert summary["decision_current"] is True
    assert backend.calls == 1
    reviewer.observe([], state="printing", filename="different.gcode", observed_job_id="observed-2")
    assert reviewer.status()["verdict"] is None
    assert reviewer.close()
