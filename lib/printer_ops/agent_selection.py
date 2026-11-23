"""Retain explicit printer selector intent until shared admission is concrete.

This stores operator selection and printer observations, not owner/liveness
state. Native discovery is used only to resolve an explicit unresolved selector.
Once resolved, the shared broker owns exact recipient incarnations and retries.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, Protocol

from printer_ops.agent_incidents import IncidentJournal, identity
from printer_ops.agent_subscriptions import (
    SelectedDelivery,
    BrokerReceiptError,
    Receipt,
)
from printer_ops.watch import Event


class SelectionBroker(SelectedDelivery, Protocol):
    """A producer journal location alongside the shared selected-delivery call."""

    root: Path


class SelectedRoute:
    """An unresolved title/prefix/PID must not silently redirect to fallback."""

    def __init__(
        self, target: str, broker: SelectionBroker, discover: Callable[[], list[str]]
    ) -> None:
        self.target, self.broker, self.discover = target, broker, discover
        self.journal = getattr(broker, "journal", None) or IncidentJournal(broker.root)
        self.kind = "steer-selection-" + identity(target)
        self.resolved: list[str] | None = None
        self.printers: set[str] = set()
        register = getattr(broker, "on_unadmitted", None)
        if register:
            register(self.retry)

    def submit(self, printer: str, events: list[Event], message: str) -> Receipt | None:
        self.printers.add(printer)
        data = {"events": [asdict(event) for event in events], "message": message}
        key = "steer-intake:" + identity(printer, self.target, data)
        payload = self.journal.intent(key, printer, self.kind, lambda: data)
        return self._submit(key, printer, payload)

    def _recipients(self, key: str, printer: str) -> list[str]:
        chosen = self.journal.get_intent(key + ":recipients")
        if chosen is not None:
            return list(chosen["recipients"])
        if self.resolved is None:
            recipients = sorted(set(self.discover()))
            if not recipients or len(recipients) > 64:
                raise RuntimeError(
                    "The explicit selector needs between one and 64 exact conversations."
                )
            self.resolved = recipients
        chosen = self.journal.intent(
            key + ":recipients",
            printer,
            "selected-targets",
            lambda: {"recipients": self.resolved},
        )
        return list(chosen["recipients"])

    def _submit(
        self, key: str, printer: str, payload: dict[str, Any]
    ) -> Receipt | None:
        try:
            recipients = self._recipients(key, printer)
            receipt = self.broker.deliver(
                printer,
                [Event(**row) for row in payload["events"]],
                payload["message"],
                recipients=recipients,
                purpose="steer",
            )
        except BrokerReceiptError as exc:
            if exc.retained:
                self.journal.complete_intent(key, compact=True)
            else:
                self._wake()
            return None
        except (OSError, RuntimeError):
            self._wake()
            return None
        self.journal.complete_intent(key, compact=True)
        return receipt

    def _wake(self) -> None:
        wake = getattr(self.broker, "retry_unadmitted", None)
        if wake:
            wake()

    def retry(self) -> bool:
        """Only an unresolved producer intent causes discovery work or a deadline."""
        pending = False
        printers = self.printers | set(getattr(self.broker, "policies", {}))
        for printer in printers:
            for key, payload in self.journal.intents(printer, self.kind):
                receipt = self._submit(key, printer, payload)
                pending = receipt is None or pending
                self._fallback(receipt, payload)
        return pending

    def _fallback(self, receipt: Receipt | None, payload: dict[str, Any]) -> None:
        if (
            receipt is None
            or receipt.status != "recorded"
            or receipt.data.get("reason") != "explicit_recipients_dead"
        ):
            return
        dispatch = getattr(self.broker, "dispatch", None)
        if dispatch:
            dispatch([Event(**row) for row in payload["events"]])
