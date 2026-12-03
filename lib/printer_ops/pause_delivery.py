"""Apply qualified emergency pauses before delivering alerts to people or agents.

The normal AutoPauser owns evidence, ownership and current-job checks. This layer
only separates that safety action from notification preferences and records its
outcome even when no notification route is configured.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol

from printer_ops.watch import CRITICAL, Event

if TYPE_CHECKING:
    from printer_ops.auto_pause import PauseResult
    from printer_ops.subscriptions import DeliveryState


class Pauser(Protocol):
    def pause(self, events: list[Event]) -> PauseResult | None: ...


def _log(message: str) -> None:
    print(f"watch: {message}", file=sys.stderr, flush=True)


def _trigger(pauser: Pauser, events: list[Event]) -> Event | None:
    """Correlate a crash with the same evidence and freshness policy as AutoPauser."""
    from printer_ops.auto_pause import qualifying_event

    try:
        return qualifying_event(
            events, now=getattr(pauser, "clock", time.time)(),
            max_age_s=getattr(pauser, "max_event_age_s", 600.0),
        )
    except Exception:
        return None


def _failed_event(printer: str, error: Exception, trigger: Event | None) -> Event:
    detail = f"automatic pause crashed: {type(error).__name__}: {str(error)[:200]}"
    data = {"outcome": "failed", "detail": detail}
    if trigger is not None:
        data.update(trigger_kind=trigger.kind, trigger_key=trigger.key or f"{printer}:{trigger.kind}")
        if trigger.data.get("review_request_id"):
            data.update(review_request_id=trigger.data["review_request_id"], action_status="actual_or_unknown",
                        review_request=trigger.data.get("review_request"), review_result=trigger.data.get("review_result"))
    return Event(
        printer, "auto_pause", CRITICAL,
        f"automatic pause failed: {type(error).__name__}: {str(error)[:200]}",
        data, ts=trigger.ts if trigger is not None else time.time(),
    )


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


def _event_key(event: Event) -> str:
    return event.key or f"{event.printer}:{event.kind}"


def _frame_key(event: Event) -> tuple[object, ...]:
    return event.printer, event.ts, event.data.get("file"), event.data.get("job_id")


def _bind_frame(outcome: Event, trigger: Event | None, events: list[Event]) -> Event:
    """Share a result only with qualified findings of this same frame and job."""
    if trigger is None:
        return outcome
    from printer_ops.auto_pause import qualifying_event

    keys = [
        _event_key(event) for event in events
        if _frame_key(event) == _frame_key(trigger)
        and qualifying_event([event], now=trigger.ts) is not None
    ]
    return replace(outcome, data={**outcome.data, "related_trigger_keys": keys})


def _outcome_keys(outcome: Event) -> set[tuple[str, str]]:
    keys = {str(outcome.data.get("trigger_key", ""))}
    related = outcome.data.get("related_trigger_keys", [])
    if isinstance(related, list):
        keys.update(key for key in related if isinstance(key, str))
    return {(outcome.printer, key) for key in keys}


def related_outcomes(events: list[Event], outcomes: list[Event]) -> list[Event]:
    """Outcome receipts follow qualified peers without claiming other alerts."""
    keys = {(event.printer, _event_key(event)) for event in events}
    return [outcome for outcome in outcomes if _outcome_keys(outcome) & keys]


def with_pause_context(events: list[Event], outcomes: list[Event]) -> list[Event]:
    """Keep the trigger's filters and show the pause fact even when data is truncated."""
    by_trigger = {key: outcome for outcome in outcomes for key in _outcome_keys(outcome)}
    routed = []
    for event in events:
        outcome = by_trigger.get((event.printer, event.key or f"{event.printer}:{event.kind}"))
        if outcome is not None:
            event = replace(
                event,
                text=f"{event.text}\n{outcome.text}",
                data={**event.data, "auto_pause": dict(outcome.data)},
            )
        routed.append(event)
    return [*routed, *outcomes]


ACTIONABLE_OUTCOMES = frozenset({"paused", "pause_unverified", "failed"})


def notification_route(event: Event) -> str | None:
    data = event.data if event.kind == "auto_pause" else event.data.get("auto_pause")
    if isinstance(data, dict) and data.get("notification_delivered") is True:
        route = data.get("notification_route")
        if route in ("registered", "tg"):
            return str(route)
    return None


def notice_events(outcome: Event, events: list[Event], taken: set[int]) -> list[Event]:
    """Coalesce the exact pending phone batch; this does not attach pause context."""
    return [event for event in events if event.printer == outcome.printer
            and event.kind != "auto_pause" and id(event) not in taken] + [outcome]


def with_notice_context(events: list[Event], outcomes: list[Event],
                        reports: dict[int, str], taken: set[int], tg_taken: set[int]) -> list[Event]:
    """Tell private agents which native facts already reached a configured human route."""
    routes = {key: reports[id(outcome)] for outcome in outcomes if id(outcome) in reports
              for key in _outcome_keys(outcome)}
    routed = []
    for event in events:
        sent_to_tg = id(event) in tg_taken and event.kind != "auto_pause"
        route = routes.get((event.printer, _event_key(event)))
        if route is not None and id(event) not in taken:
            data = {**event.data["auto_pause"], "notification_delivered": True,
                    "notification_route": route}
            event = replace(event, data={**event.data, "auto_pause": data},
                            text=f"{event.text}\nNative pause notice delivered via {route}; do not duplicate it.")
        if sent_to_tg:
            event = replace(event, data={**event.data, "tg_notification_delivered": True})
        routed.append(event)
    return routed


class EmergencyPauses:
    def __init__(self) -> None:
        self.pausers: dict[str, Pauser] = {}
        self.ledgers: dict[str, DeliveryState] = {}
        self.stderr: dict[str, bool] = {}

    def configure(
        self,
        printer: str,
        policy: str,
        ledger: DeliveryState,
        *,
        dry_run: bool,
        stdout: bool = True,
    ) -> None:
        if dry_run or policy == "off":
            self.pausers.pop(printer, None)
            self.ledgers.pop(printer, None)
            self.stderr.pop(printer, None)
            return
        from printer_ops.auto_pause import AutoPauser

        self.pausers[printer] = AutoPauser(printer)
        self.ledgers[printer] = ledger
        self.stderr[printer] = not stdout

    def process(self, events: list[Event]) -> list[Event]:
        outcomes: list[Event] = []
        for printer in dict.fromkeys(event.printer for event in events):
            pauser = self.pausers.get(printer)
            if pauser is None:
                continue
            mine = [event for event in events if event.printer == printer]
            trigger = _trigger(pauser, mine)
            try:
                result = pauser.pause(mine)
            except Exception as exc:
                outcome = _failed_event(printer, exc, trigger)
            else:
                if result is None:
                    continue
                outcome = self._event(result)
                trigger = result.event
            outcome = _bind_frame(outcome, trigger, mine)
            self._record(outcome)
            outcomes.append(outcome)
        return outcomes

    @staticmethod
    def _event(result: PauseResult) -> Event:
        _log(f"{result.printer}: automatic pause {result.outcome}: {result.detail}")
        action = {
            "paused": "paused the print",
            "pause_unverified": "asked the printer to pause but it did not confirm",
            "failed": "could NOT pause the print",
            "skipped": "did not pause the print",
        }[result.outcome]
        event = result.to_event()
        return replace(event, text=f"watcher {action}: {result.detail}",
                       data={**event.data, "webui": result.webui})

    def _record(self, event: Event) -> None:
        ledger = self.ledgers[event.printer]
        try:
            ledger.bump(event.printer, f"auto_pause_{event.data['outcome']}")
        except Exception as exc:
            _log(f"{event.printer}: cannot record pause counter: {exc}")
        try:
            self._journal(event)
        except Exception as exc:
            _log(f"{event.printer}: cannot record pause event: {exc}")

    def _journal(self, event: Event) -> None:
        from printer_ops.printer_agent import agent_dir

        line = json.dumps(event.to_json(), ensure_ascii=False, default=str)
        if self.stderr.get(event.printer, True):
            print(line, file=sys.stderr, flush=True)
        directory = agent_dir(event.printer)
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "events.jsonl").open("a", encoding="utf-8") as output:
            output.write(line + "\n")
