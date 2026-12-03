"""Ordinary critical retries need an exact factual protection receipt, never a sink ACK."""
from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from printer_ops.watch import CRITICAL, Event
from printer_ops.watch_sinks import Dispatcher


def trigger(*, printer: str = "k1se", key: str = "k1se:camera:1", kind: str = "vision_spaghetti") -> Event:
    return Event(printer, kind, CRITICAL, "suspicious capture", {"file": "part.gcode"}, key=key, ts=990.0)


def outcome(event: Event, status: object = "known_unsent", **data: Any) -> Event:
    return Event(
        event.printer, "auto_pause", CRITICAL, "native guard result",
        {"trigger_key": event.key, "trigger_kind": event.kind, "action_status": status,
         "outcome": "skipped", "detail": "native capture proof was unavailable",
         "retry_reason": "capture_binding", "job_id": "job-A", "job_start": 900.0,
         "filename": "part.gcode", **data},
        ts=event.ts,
    )


class OutcomeDispatcher(Dispatcher):
    def __init__(self, outcomes: list[Event]) -> None:
        super().__init__(clock=lambda: 1000.0)
        self.outcomes = outcomes
        self.calls: list[list[Event]] = []

    def _pause_before_delivery(self, events: list[Event]) -> list[Event]:
        self.calls.append(events)
        return self.outcomes


def dispatcher_for(outcomes: list[Event]) -> tuple[Dispatcher, list[list[Event]]]:
    dispatcher = OutcomeDispatcher(outcomes)
    return dispatcher, dispatcher.calls


@pytest.mark.parametrize("status", ["known_unsent", "actual_or_unknown", "previous_claim"])
def test_ordinary_guard_receipt_preserves_native_reason_and_identity(status: str) -> None:
    event = trigger()
    result = outcome(event, status, native_binding={"fixture": "opaque native receipt field"})
    dispatcher, calls = dispatcher_for([result])
    receipts = dispatcher.process_protection([event])
    assert len(calls) == 1 and calls[0] == [event]
    assert receipts[event.key] == {
        **result.data, "printer": event.printer, "source_trigger_key": event.key,
        "matched_trigger_kind": event.kind,
    }


def test_absent_pauser_or_receipt_never_becomes_known_unsent() -> None:
    dispatcher = Dispatcher(clock=lambda: 1000.0)
    assert dispatcher.process_protection([trigger()]) == {}
    dispatcher, calls = dispatcher_for([])
    assert dispatcher.process_protection([trigger()]) == {}
    assert len(calls) == 1


@pytest.mark.parametrize("status", [None, [], {}, "sent"])
def test_malformed_action_status_is_unknown(status: object) -> None:
    event = trigger()
    dispatcher, _ = dispatcher_for([outcome(event, status)])
    assert dispatcher.process_protection([event]) == {}


@pytest.mark.parametrize("replacement", [
    {"trigger_key": None}, {"trigger_kind": "different_kind"},
    {"outcome": "paused"}, {"outcome": None}, {"detail": None},
])
def test_malformed_or_contradictory_known_unsent_receipt_is_unknown(replacement: dict[str, Any]) -> None:
    event = trigger()
    dispatcher, _ = dispatcher_for([outcome(event, **replacement)])
    assert dispatcher.process_protection([event]) == {}


def test_only_explicit_same_frame_accepted_peers_receive_a_receipt() -> None:
    first = trigger()
    peer = trigger(key="k1se:camera:2", kind="vision_part_detached")
    absent = trigger(key="k1se:camera:not-sent")
    other_frame = replace(trigger(key="k1se:camera:old"), ts=989.0)
    result = outcome(first, related_trigger_keys=[peer.key, absent.key, other_frame.key])
    dispatcher, _ = dispatcher_for([result])
    receipts = dispatcher.process_protection([first, peer, other_frame])
    assert set(receipts) == {first.key, peer.key}
    assert receipts[peer.key]["trigger_key"] == peer.key
    assert receipts[peer.key]["source_trigger_key"] == first.key
    assert receipts[peer.key]["trigger_kind"] == first.kind
    assert receipts[peer.key]["matched_trigger_kind"] == peer.kind


@pytest.mark.parametrize("mismatch", ["printer", "key", "timestamp"])
def test_foreign_or_stale_receipt_cannot_rearm_original_event(mismatch: str) -> None:
    event = trigger()
    result = outcome(event)
    if mismatch == "printer":
        result = replace(result, printer="u1")
    elif mismatch == "key":
        result = replace(result, data={**result.data, "trigger_key": "k1se:camera:old"})
    else:
        result = replace(result, ts=989.0)
    dispatcher, _ = dispatcher_for([result])
    assert dispatcher.process_protection([event]) == {}


def test_conflicting_native_receipts_are_unknown_not_last_writer_wins() -> None:
    event = trigger()
    dispatcher, _ = dispatcher_for([outcome(event, "previous_claim"), outcome(event, "known_unsent")])
    assert dispatcher.process_protection([event]) == {}


def test_notification_dedup_does_not_hide_a_factual_guard_receipt() -> None:
    event = trigger()
    dispatcher, calls = dispatcher_for([outcome(event)])
    assert dispatcher.process_protection([event])[event.key]["action_status"] == "known_unsent"
    assert dispatcher.process_protection([event])[event.key]["action_status"] == "known_unsent"
    assert calls == [[event], [event]]


def test_legacy_notification_and_review_api_are_unchanged() -> None:
    event = trigger(kind="vision_review_confirmed")
    event = replace(event, data={**event.data, "review_request_id": "request-1"})
    result = outcome(event, review_request_id="request-1")
    legacy, _ = dispatcher_for([result])
    assert legacy.process([event]) == []
    reviewer, _ = dispatcher_for([result])
    receipts = reviewer.process_review([event])
    assert set(receipts) == {"request-1"}
    assert receipts["request-1"]["action_status"] == "known_unsent"
    assert "source_trigger_key" not in receipts["request-1"]
