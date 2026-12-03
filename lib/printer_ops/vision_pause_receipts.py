"""Correlate actual guarded-pause outcomes with camera and OMP review evidence.

Notification acceptance is never treated as a hardware action receipt.
"""
from __future__ import annotations

from typing import Any
from printer_ops.watch import Event


def review_receipts(outcomes: list[Event]) -> dict[str, dict[str, Any]]:
    """Only explicit protection-stage receipts can classify a review's hardware admission."""
    receipts = {}
    for outcome in outcomes:
        data = outcome.data
        ident, status = data.get("review_request_id"), data.get("action_status")
        if isinstance(ident, str) and ident and isinstance(status, str) and status in {"known_unsent", "actual_or_unknown", "previous_claim"}:
            receipts[ident] = {"review_request_id": ident, "action_status": status,
                               "outcome": data.get("outcome"), "detail": data.get("detail"),
                               "job_id": data.get("job_id"), "printer": outcome.printer,
                               "review_request": data.get("review_request"), "review_result": data.get("review_result")}
    return receipts


def _receipt_source(outcome: Event, accepted: dict[tuple[str, str], Event]) -> Event | None:
    if outcome.kind != "auto_pause" or not isinstance(outcome.data, dict):
        return None
    key = outcome.data.get("trigger_key")
    if not isinstance(key, str) or not key:
        return None
    return accepted.get((outcome.printer, key))


def _protection_receipt(outcome: Event, source: Event, event: Event) -> dict[str, Any] | None:
    data = outcome.data
    status, result = data.get("action_status"), data.get("outcome")
    if not isinstance(status, str) or status not in {"known_unsent", "actual_or_unknown", "previous_claim"}:
        return None
    if not isinstance(result, str) or result not in {"paused", "pause_unverified", "failed", "skipped"}:
        return None
    if not isinstance(data.get("detail"), str) or not data["detail"].strip():
        return None
    if status == "known_unsent" and result in {"paused", "pause_unverified"}:
        return None
    if data.get("trigger_kind") != source.kind or outcome.ts != source.ts or _frame_key(event) != _frame_key(source):
        return None
    return {**data, "printer": outcome.printer, "trigger_key": event.key,
            "source_trigger_key": source.key, "matched_trigger_kind": event.kind}


def _record_protection_receipt(receipts: dict[str, dict[str, Any]], seen: set[str],
                               outcome: Event, source: Event, event: Event) -> None:
    if event.key in seen:
        receipts.pop(event.key, None)  # Multiple native results are ambiguous, never last-writer wins.
        return
    seen.add(event.key)
    receipt = _protection_receipt(outcome, source, event)
    if receipt is not None:
        receipts[event.key] = receipt


def protection_receipts(events: list[Event], outcomes: list[Event]) -> dict[str, dict[str, Any]]:
    """Native admission facts for exact accepted triggers; missing is unknown, never unsent.

    Explicit qualified same-frame peers retain the primary trigger key and kind. Native
    retry_reason and job identity pass through unchanged; this layer grants no retry policy.
    """
    accepted = {(event.printer, event.key): event for event in events if event.key}
    receipts: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for outcome in outcomes:
        source = _receipt_source(outcome, accepted)
        if source is None:
            continue
        for key in _outcome_keys(outcome):
            event = accepted.get(key)
            if event is not None:
                _record_protection_receipt(receipts, seen, outcome, source, event)
    return receipts


def _frame_key(event: Event) -> tuple[object, ...]:
    return event.printer, event.ts, event.data.get("file"), event.data.get("job_id")


def _outcome_keys(outcome: Event) -> set[tuple[str, str]]:
    keys = {str(outcome.data.get("trigger_key", ""))}
    related = outcome.data.get("related_trigger_keys", [])
    if isinstance(related, list):
        keys.update(key for key in related if isinstance(key, str))
    return {(outcome.printer, key) for key in keys}
