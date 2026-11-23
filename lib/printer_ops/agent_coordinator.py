"""Printer observations over the shared agent subscription lifecycle."""

from __future__ import annotations

import datetime
import json
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from printer_ops.agent_incidents import CLOSED_STATES, IncidentJournal, identity
from printer_ops.agent_subscriptions import (
    AgentSubscriptions,
    BrokerReceiptError,
    Receipt,
    prepare_profile,
    source_for,
)
from printer_ops.agent_watch import SharedWatch
from printer_ops.watch import Event


def fresh_printer_status(printer: str) -> dict[str, Any] | None:
    """One read-only device request after a real loss, with no raw payload logging."""
    from printer_ops.watch_sinks import find_tool

    command = find_tool("3d")
    if not command:
        return None
    try:
        result = subprocess.run(
            [command, "printer", "status", printer, "--json", "--secs", "5"],
            text=True,
            capture_output=True,
            timeout=15,
        )
        value = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("printer") != printer
        or not isinstance(value.get("state"), str)
    ):
        return None
    return {key: value.get(key) for key in ("state", "filename", "progress")}


class PrinterBroker(AgentSubscriptions):
    """Domain intent persists before CLI admission; shared watch owns later work."""

    def __init__(
        self,
        *,
        journal: IncidentJournal | None = None,
        probe: Callable[[str], dict[str, Any] | None] = fresh_printer_status,
        on_error: Callable[[str], None] | None = None,
        watch_factory: Callable[..., SharedWatch] = SharedWatch,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.journal = journal or IncidentJournal(self.root)
        self.probe = probe
        self.on_error = on_error or (lambda _: None)
        self.policies: dict[str, bool] = {}
        self.timeouts: dict[str, float] = {}
        if self.prepare is prepare_profile:
            self.prepare = self._prepare_printer
        self.dispatch: Callable[[list[Event]], Any] | None = None
        self.watches: dict[str, SharedWatch] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._retry: threading.Thread | None = None
        self._callbacks: list[Callable[[str, dict[str, Any]], None]] = []
        self._ready_callbacks: list[Callable[[str], None]] = []
        self.watch_factory = watch_factory
        self._unadmitted: list[Callable[[], bool]] = []

    def configure(
        self, printer: str, launch: bool, startup_timeout_seconds: float = 90.0
    ) -> None:
        self.policies[printer] = launch
        self.timeouts[printer] = startup_timeout_seconds

    def _prepare_printer(self, printer: str) -> None:
        from printer_ops.agent_profile import ensure_shared_profile

        ensure_shared_profile(
            printer, startup_timeout_seconds=self.timeouts.get(printer, 90.0)
        )

    def on_receipt(self, callback: Callable[[str, dict[str, Any]], None]) -> None:
        self._callbacks.append(callback)

    def on_ready(self, callback: Callable[[str], None]) -> None:
        self._ready_callbacks.append(callback)

    def on_unadmitted(self, callback: Callable[[], bool]) -> None:
        """Domain selection may need retry before a concrete shared event exists."""
        self._unadmitted.append(callback)

    def retry_unadmitted(self) -> None:
        self._wake.set()

    def _submit(
        self, printer: str, packet: dict[str, Any], recipients: Sequence[str] | None
    ) -> Receipt:
        self.guard()
        packet = dict(packet)
        packet.setdefault(
            "domain_fallback_allowed",
            self.policies.get(printer, packet.get("launch_if_vacant", False)),
        )
        packet = self.journal.stage(printer, packet, recipients)
        try:
            receipt = super()._submit(printer, packet, recipients)
        except BrokerReceiptError as exc:
            exc.retained = True
            self._wake.set()
            raise
        self.journal.admitted(packet["event_id"], receipt.data)
        return receipt

    def start(self, dispatch: Callable[[list[Event]], Any]) -> None:
        from printer_ops.printer_agent import spawn_refusal

        if self.watch_factory is SharedWatch and (reason := spawn_refusal()):
            raise BrokerReceiptError(
                f"The real shared lifecycle watch is refused under a test ({reason}).",
                uncertain=False,
            )
        self.dispatch = dispatch
        if self._retry is not None:
            return
        self._retry = threading.Thread(
            target=self._admission_worker, name="printer-admission", daemon=True
        )
        self._retry.start()
        for printer in self.policies:
            watch = self.watch_factory(
                printer,
                self.command,
                lambda msg, p=printer: self.message(p, msg),
                lambda p=printer: self.prepare(p),
                self.on_error,
            )
            self.watches[printer] = watch
            watch.start()
        self._wake.set()

    def _retry_pending(self) -> bool:
        pending = False
        for printer in self.policies:
            for item in self.journal.pending(printer):
                pending = not self._retry_item(printer, item) or pending
        for retry in self._unadmitted:
            pending = retry() or pending
        return pending

    def _retry_item(self, printer: str, item: dict[str, Any]) -> bool:
        try:
            receipt = super()._submit(printer, item["packet"], item["recipients"])
            self.journal.admitted(item["packet"]["event_id"], receipt.data)
        except BrokerReceiptError:
            return False
        return True

    def _admission_worker(self) -> None:
        delay: float | None = None
        while not self._stop.is_set():
            self._wake.wait(delay)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                pending = self._retry_pending()
            except BrokerReceiptError:
                self.on_error("The printer producer journal cannot be reconciled.")
                pending = True
            if pending:
                self._wake.clear()  # calls made during this retry must not defeat its backoff
            delay = min(60.0, (delay or 2.5) * 2) if pending else None

    def message(self, printer: str, message: dict[str, Any]) -> None:
        if (
            type(message.get("protocol_version")) is not int
            or message["protocol_version"] != 1
        ):
            raise RuntimeError("unsupported shared lifecycle protocol")
        if message.get("source") != source_for(printer):
            raise RuntimeError("shared lifecycle source mismatch")
        kind = message.get("type")
        if kind == "delivery_receipt":
            for callback in self._callbacks:
                callback(printer, message.get("receipt", {}))
        elif kind == "subscriber_lost":
            self._loss(printer, message, acknowledge=True)
        elif kind == "ready":
            for ready_callback in self._ready_callbacks:
                ready_callback(printer)
            active = self.journal.active(printer)
            if (
                active
                and message.get("native_state") == "vacant"
                and message.get("loss_pending") is False
            ):
                event_id = "startup-" + identity(
                    message.get("authority_id"),
                    message.get("revision"),
                    active["incident_id"],
                )
                self._loss(
                    printer, {**message, "event_id": event_id}, acknowledge=False
                )

    def _loss(
        self, printer: str, message: dict[str, Any], *, acknowledge: bool
    ) -> None:
        event_id = message.get("event_id")
        if not isinstance(event_id, str) or not isinstance(
            message.get("observed_at"), str
        ):
            raise RuntimeError("invalid shared lifecycle loss")
        decision = self.journal.decision(event_id)
        if decision is None:
            active = self.journal.active(printer)
            decision = self.journal.decide_loss(
                printer, message, self.probe(printer) if active else None
            )
        if decision is None:
            return  # unknown fresh device state: shared loss stays unacknowledged
        if not self.journal.routed(event_id):
            self._route_decision(printer, decision)
            self.journal.mark_routed(event_id)
        if acknowledge:
            reply = self._request("watch-ack", printer, "--event-id", event_id)
            if (
                reply.get("status") != "acknowledged"
                or reply.get("event_id") != event_id
                or reply.get("source") != source_for(printer)
            ):
                raise BrokerReceiptError(
                    "The domain loss acknowledgement was not confirmed."
                )

    def _route_decision(self, printer: str, decision: dict[str, Any]) -> None:
        if decision.get("close"):
            self._submit(printer, decision["close"], [])
        elif decision["events"]:
            if self.dispatch is None:
                raise RuntimeError("printer routing is not ready")
            events = [Event(**event) for event in decision["events"]]
            routed = self.dispatch(events)
            if (
                isinstance(routed, list)
                and len(routed) < len(events)
                and decision.get("launch")
            ):
                raise BrokerReceiptError(
                    "The retained printer revision has not reached a durable route.",
                    retained=True,
                )

    def observe(self, events: list[Event]) -> None:
        """An actual device state event may close a print, without extra observer messages."""
        for event in events:
            state = event.data.get("to", event.data.get("state"))
            if event.kind not in {"state", "snapshot"} or state not in CLOSED_STATES:
                continue
            active = self.journal.active(event.printer)
            if not active:
                continue
            message = {
                "event_id": "state-"
                + identity(event.key, event.ts, active["incident_id"]),
                "observed_at": datetime.datetime.fromtimestamp(
                    event.ts, datetime.timezone.utc
                ).isoformat(),
            }
            decision = self.journal.decide_loss(
                event.printer, message, {"state": state}
            )
            if decision and decision.get("close"):
                try:
                    self._submit(event.printer, decision["close"], [])
                except BrokerReceiptError:
                    self._wake.set()

    def retire_domain(self, printer: str) -> None:
        self.guard()
        active = self.journal.active(printer)
        if not active:
            return
        packet = self.journal.intent(
            "retire:" + active["incident_id"],
            printer,
            "retire",
            lambda: {
                "source": source_for(printer),
                "event_id": "3d:retired:" + identity(active["incident_id"]),
                "incident_id": active["incident_id"],
                "phase": "recovered",
                "kind": "printer-retired",
                "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "launch_if_vacant": False,
                "reason": "Explicit printer worker stop or completed handoff.",
            },
        )
        self.journal.retire(printer)
        self._submit(printer, packet, [])

    def close(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        self._stop.set()
        self._wake.set()
        for watch in self.watches.values():
            watch.close(max(0.0, deadline - time.monotonic()))
        if self._retry is not None:
            self._retry.join(max(0.0, deadline - time.monotonic()))
