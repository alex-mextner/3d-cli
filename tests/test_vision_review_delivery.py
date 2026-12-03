"""A notification return value cannot stand in for a protection-stage hardware receipt."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from printer_ops.vision_pause_receipts import review_receipts
from printer_ops.vision_review import VisionReviewer
from printer_ops.watch import CRITICAL, Event
from printer_ops.watch_sinks import Dispatcher
from test_vision_review_contract import Backend
from test_vision_review_runtime import Adapter, append_frames, archive


@pytest.fixture(autouse=True)
def mocked_storage_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("os.fsync", lambda _fd: None)


@pytest.mark.parametrize("status", ["known_unsent", "actual_or_unknown", "previous_claim"])
def test_guard_receipt_is_returned_even_without_any_notification_sink(
    status: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = Event("k1se", "vision_review_confirmed", CRITICAL, "review", {"review_request_id": "request-1"}, ts=990.0)
    outcome = Event("k1se", "auto_pause", CRITICAL, "guard result",
                    {"review_request_id": "request-1", "action_status": status, "outcome": "skipped"}, ts=990.0)
    dispatcher = Dispatcher(clock=lambda: 1000.0)
    monkeypatch.setattr(dispatcher, "_pause_before_delivery", lambda _events: [outcome])
    receipts = dispatcher.process_review([trigger])
    assert receipts["request-1"]["action_status"] == status
    assert receipts["request-1"]["printer"] == "k1se"
    normal = Dispatcher(clock=lambda: 1000.0)
    monkeypatch.setattr(normal, "_pause_before_delivery", dispatcher._pause_before_delivery)
    assert normal.process([trigger]) == []


@pytest.mark.parametrize("status", [None, [], {}, "sent"])
def test_malformed_receipt_is_unknown_instead_of_known_unsent(status: object) -> None:
    event = Event("k1se", "auto_pause", CRITICAL, "untrusted receipt",
                  {"review_request_id": "request-1", "action_status": status}, ts=990.0)
    assert review_receipts([event]) == {}
    result: dict[str, Any] = {}
    delivered = {"request-1": {"review_request_id": "request-1", "printer": "k1se", "action_status": status}}
    assert VisionReviewer._guard_admission(event, result, delivered) == "unknown"


@pytest.mark.parametrize("status,expected_calls", [
    ("known_unsent", 2), ("actual_or_unknown", 1), ("previous_claim", 1), (None, 1),
])
def test_only_factual_known_unsent_guard_refusal_allows_fresh_review(
    tmp_path: Path, status: str | None, expected_calls: int,
) -> None:
    clock, backend = [1000.0], Backend()

    def deliver(events: list[Event]) -> object:
        if status is None:
            return []  # No agent accepted this notification; that says nothing about PAUSE.
        ident = events[0].data["review_request_id"]
        return {ident: {"review_request_id": ident, "printer": "k1se", "action_status": status}}

    reviewer = VisionReviewer("k1se", adapter_factory=Adapter, deliver=deliver,
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: clock[0])
    event = archive(tmp_path)
    reviewer.run_once(event)
    clock[0] = 1070.0
    append_frames(event, (1050.0, 1060.0))
    reviewer.run_once(event)
    assert backend.calls == expected_calls
    saved = json.loads(reviewer.state_path.read_text())
    assert saved["action_submission"] == (status or "unknown")
    result = json.loads(Path(saved["result"]).read_text())
    if status:
        assert result["guard_receipt"]["action_status"] == status
    else:
        assert "guard_receipt" not in result


def test_confirmed_known_unsent_does_not_resolve_early_concern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def deliver(events: list[Event]) -> dict[str, Any]:
        ident = events[0].data["review_request_id"]
        return {ident: {"review_request_id": ident, "printer": "k1se", "action_status": "known_unsent"}}

    reviewer = VisionReviewer("k1se", adapter_factory=Adapter, deliver=deliver,
                              model="anthropic/claude-sonnet-5-5", backend=Backend(),
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    monkeypatch.setattr(reviewer, "_start", lambda target, argument: target(argument))
    reviewer.observe([archive(tmp_path)], state="printing", filename="part.gcode", observed_job_id="observed-1")
    assert reviewer.resolved_segments() == []
