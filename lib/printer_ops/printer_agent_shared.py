"""Printer domain reporting over the shared subscription lifecycle.

This adapter never starts, scans, signals, or retries a worker independently.
The broker owns its native endpoint and pending delivery; this class retains
only printer reporting and immutable handoff request facts.
"""

from __future__ import annotations

import hashlib
import subprocess
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from printer_ops.agent_incidents import IncidentJournal
from printer_ops.agent_subscriptions import (
    AgentSubscriptions,
    DeliveryBroker,
    Receipt,
    Runner,
    source_for,
)
from printer_ops.subscriptions import DeliveryState, iso
from printer_ops.watch import Event

_REAL_RUN = subprocess.run
Delivery = Callable[[str, list[Event], str], Receipt]


class Broker(DeliveryBroker, Protocol):
    def publish(
        self,
        printer: str,
        events: list[Event],
        message: str,
        *,
        launch: bool = True,
        phase: str = "opened",
        purpose: str = "repair",
    ) -> Receipt: ...

    def retire(self, printer: str) -> dict[str, Any]: ...


def _owned_host(printer: str, broker: DeliveryBroker) -> dict[str, Any] | None:
    result = broker.status(printer)
    if (
        type(result.get("protocol_version")) is not int
        or result["protocol_version"] != 1
        or result.get("source") != source_for(printer)
    ):
        return None
    owned = result.get("owned")
    if (
        not isinstance(owned, dict)
        or owned.get("state") != "present"
        or owned.get("owned") is not True
    ):
        return None
    endpoint = owned.get("endpoint")
    if not isinstance(endpoint, dict) or not all(
        isinstance(endpoint.get(key), str) and endpoint[key]
        for key in ("session_id", "instance_id")
    ):
        return None
    if type(endpoint.get("pid")) is not int or endpoint["pid"] <= 0:
        return None
    return {**endpoint, "sessionId": endpoint["session_id"]}


def request_handoff(
    printer: str,
    subscriber: dict[str, Any],
    *,
    broker: DeliveryBroker,
    state: DeliveryState,
    clock: Callable[[], float] = time.time,
    intents: IncidentJournal | None = None,
) -> bool:
    """Request an owned worker's summary through delivery-only transport."""
    host = _owned_host(printer, broker)
    target = subscriber.get("sessionId") or subscriber.get("session_id")
    if host is None or not isinstance(target, str) or not target:
        return False
    identity = f"{host['session_id']}:{host['instance_id']}->{target}"
    key = hashlib.sha256(identity.encode()).hexdigest()
    if key in state.agent(printer).get("handoff_asked", []):
        return False
    journal = (
        intents
        or getattr(broker, "journal", None)
        or IncidentJournal(state.path.parent / "agent-subscriptions")
    )
    request = journal.intent(
        "handoff-request:" + key,
        printer,
        "handoff-request",
        lambda: {
            "ts": clock(),
            "target": target,
            "sender": host["session_id"],
            "text": (
                f"[3d printer agent] Session {target} has subscribed to {printer} alerts. "
                "Prepare a summary before the shared broker retires this temporary worker. Run:\n"
                f"3d printer agent handoff {printer} --summary '<alerts seen, verdicts, what you told the user>'"
            ),
        },
    )
    event = Event(
        printer,
        "agent_handoff",
        "info",
        request["text"],
        {"from": request["sender"], "to": request["target"]},
        key=f"handoff:{key}",
        ts=request["ts"],
    )
    receipt = broker.deliver(
        printer,
        [event],
        request["text"],
        recipients=[request["sender"]],
        purpose="handoff-request",
    )
    if not receipt.delivered:
        return False

    def accepted(data: dict[str, Any]) -> None:
        row = data["agents"].setdefault(printer, {})
        asked = row.setdefault("handoff_asked", [])
        if key not in asked:
            asked.append(key)
        row["handoff_asked_ts"] = iso(clock())

    state.update(accepted)
    return True


class PrinterAgents:
    """Compatibility facade; subscriber/process ownership belongs to agent-sub."""

    def __init__(
        self,
        *,
        runner: Runner = subprocess.run,
        live: Any = None,
        state: DeliveryState | None = None,
        tmux: str | None = None,
        omp: str | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        ready_timeout_s: float = 90.0,
        start_every_s: float = 600.0,
        scope: bool = True,
        broker: Broker | None = None,
        deliver_fn: Delivery | None = None,
    ) -> None:
        # Legacy lifecycle knobs are accepted for callers, never used to create a second owner.
        self.runner = runner
        self.state = state or DeliveryState()
        self.clock = clock
        self.broker: Broker = (
            broker if broker is not None else AgentSubscriptions(runner=runner)
        )
        self.deliver_fn = deliver_fn
        self._injected_broker = broker is not None
        self._receipts: dict[str, Receipt] = {}
        self.intents = getattr(self.broker, "journal", None) or IncidentJournal(
            self.state.path.parent / "agent-subscriptions"
        )

    def _refuse_under_test(self) -> None:
        from printer_ops.printer_agent import SpawnRefused, spawn_refusal

        if (
            not self._injected_broker
            and self.runner is _REAL_RUN
            and (reason := spawn_refusal())
        ):
            raise SpawnRefused(
                f"refusing the real shared printer agent under a test ({reason}); inject a broker or runner"
            )

    def record_error(self, printer: str, why: str) -> None:
        now = iso(self.clock())

        def change(data: dict[str, Any]) -> None:
            row = data["agents"].setdefault(printer, {})
            count = row.get("consecutive_errors")
            row.update(
                last_error=why,
                last_error_ts=now,
                consecutive_errors=(count if type(count) is int else 0) + 1,
            )

        self.state.update(change)

    def record_success(self, printer: str, events: list[Event]) -> None:
        self.state.set_agent(
            printer,
            last_ts=iso(self.clock()),
            last_kinds=sorted({event.kind for event in events}),
            consecutive_errors=0,
            dry_run_ts=None,
            dry_run_events=None,
        )

    def record_dry_run(self, printer: str, events: list[Event]) -> None:
        def change(data: dict[str, Any]) -> None:
            row = data["agents"].setdefault(printer, {})
            count = row.get("dry_run_events")
            row.update(
                dry_run_ts=iso(self.clock()),
                dry_run_events=(count if type(count) is int else 0) + len(events),
            )

        self.state.update(change)

    def last_receipt(self, printer: str) -> Receipt | None:
        return self._receipts.get(printer)

    def deliver(
        self,
        printer: str,
        events: list[Event],
        on_unreached: Callable[[list[Event]], None] | None = None,
    ) -> str:
        from printer_ops.printer_agent import agent_alert

        self._refuse_under_test()
        if not events:
            return "no printer events to deliver"
        text = agent_alert(events, printer)
        receipt = (
            self.deliver_fn(printer, events, text)
            if self.deliver_fn is not None
            else self.broker.publish(printer, events, text)
        )
        self._receipts[printer] = receipt
        self.state.set_agent(
            printer,
            shared_event_id=receipt.event_id,
            shared_status=receipt.status,
            shared_durable=receipt.durable,
            shared_admitted_ts=iso(self.clock()),
        )
        if receipt.delivered:
            self.record_success(printer, events)
            return f"delivered to the shared {printer} subscriber"
        if receipt.owned:
            return f"shared {printer} delivery pending ({receipt.status}); the broker owns reconciliation"
        return f"shared {printer} event {receipt.status}; no endpoint delivery was confirmed"

    def start(self, printer: str, events: list[Event]) -> str:
        """Compatibility entry point: publish; only the common broker may launch."""
        return self.deliver(printer, events)

    def host(
        self, printer: str, hosts: list[dict[str, Any]] | None = None
    ) -> dict[str, Any] | None:
        self._refuse_under_test()
        return _owned_host(printer, self.broker)

    def running(self, printer: str) -> bool:
        return self.host(printer) is not None

    def known(self, printers: Sequence[str] = ()) -> list[str]:
        """Local reporting inventory only; no worker census or launch."""
        return sorted(set(printers) | set(self.state.read()["agents"]))

    def stop(self, printer: str, *, release: bool = True) -> bool:
        self._refuse_under_test()
        result = self.broker.retire(printer)
        if (
            type(result.get("protocol_version")) is not int
            or result["protocol_version"] != 1
            or result.get("source") != source_for(printer)
        ):
            return False
        self.state.set_agent(
            printer,
            shared_retirement=result.get("status"),
            shared_retirement_reason=result.get("reason"),
        )
        if result.get("status") != "retired":
            return False
        self.state.set_agent(printer, stopped=iso(self.clock()))
        return True

    def join(self, timeout: float | None = None) -> None:
        """There is no producer-owned worker/retry thread to join."""

    def request_handoff(
        self,
        printer: str,
        subscriber: dict[str, Any],
        hosts: list[dict[str, Any]] | None = None,
    ) -> bool:
        self._refuse_under_test()
        return request_handoff(
            printer,
            subscriber,
            broker=self.broker,
            state=self.state,
            clock=self.clock,
            intents=self.intents,
        )
