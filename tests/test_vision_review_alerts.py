"""Ambiguity and complete evidence references survive both agent notification routes."""
from __future__ import annotations

from printer_ops.alert_text import render_alert
from printer_ops.printer_agent import ROLE
from printer_ops.watch import Event


def test_long_payload_keeps_raw_and_review_manifests_outside_preview() -> None:
    event = Event("k1se", "vision_detector_disagreement", "warning", "persistent", {
        "huge_score_payload": "x" * 700, "raw_frame": "/archive/1.raw.jpg", "frame": "/archive/1.annotated.jpg",
        "evidence_manifest": "/archive/1.json", "replay_dir": "/archive",
        "review_request": "/archive/reviews/incident/request.json", "review_result": "/archive/reviews/incident/result.json",
        "review_required": True,
    })
    text = render_alert([event], "alert", [], lambda _printer: "fresh snapshot")
    for path in ("/archive/1.raw.jpg", "/archive/1.json", "/archive/reviews/incident/request.json",
                 "/archive/reviews/incident/result.json"):
        assert path in text
    assert "UNRESOLVED" in text and "not probabilities" in text
    assert "Never pause, cancel" in text


def test_verifier_veto_is_not_labeled_nothing_to_judge() -> None:
    event = Event("k1se", "vision_spaghetti_vetoed", "info", "verifier disagrees", {})
    text = render_alert([event], "alert", [], lambda _printer: "fresh snapshot")
    assert "UNRESOLVED" in text and "nothing to judge" not in text


def test_temporary_role_has_uncertainty_without_broadening_printer_permissions() -> None:
    text = ROLE.format(printer="k1se", events="/events.jsonl", fresh="fresh snapshot")
    assert "UNRESOLVED" in text
    assert "most alerts are false alarms" not in text
    assert "Never pause, cancel, or send G-code" in text
    assert "explicit ok. ONE exception (policy D5)" in text
