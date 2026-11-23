"""Explicit alias resolution is durable producer work, never owner discovery."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from printer_ops.agent_incidents import IncidentJournal
from printer_ops.agent_selection import SelectedRoute
from printer_ops.agent_subscriptions import (
    BrokerReceiptError,
    Receipt,
    envelope,
    source_for,
)
from printer_ops.watch import Event


class Broker:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.journal = IncidentJournal(root)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.fail = False
        self.policies = {"u1": False}

    def deliver(
        self,
        printer: str,
        events: list[Event],
        message: str,
        *,
        recipients: Sequence[str],
        purpose: str = "observer",
    ) -> Receipt:
        packet = envelope(
            printer,
            events,
            message,
            recipients=recipients,
            launch=False,
            purpose=purpose,
        )
        self.calls.append((list(recipients), packet))
        if self.fail:
            raise BrokerReceiptError("The shared reply was lost.")
        return Receipt(
            "pending", True, source_for(printer), packet["event_id"], "a" * 64, {}
        )


def test_unknown_selector_stays_durable_and_retries_only_while_unadmitted(
    tmp_path: Path,
) -> None:
    broker = Broker(tmp_path)
    observed: list[int] = []
    available = [False]

    def discover() -> list[str]:
        observed.append(1)
        if not available[0]:
            raise RuntimeError("Selector unknown.")
        return ["exact-session"]

    route = SelectedRoute("operator title", broker, discover)
    event = Event(
        "u1", "exception", "warning", "Judge evidence.", key="event-a", ts=1000
    )
    assert route.submit("u1", [event], "Evidence.") is None
    assert broker.calls == []
    assert broker.journal.intents("u1", route.kind)
    available[0] = True
    assert route.retry() is False
    assert broker.calls[0][0] == ["exact-session"]
    assert broker.calls[0][1]["launch_if_vacant"] is False
    assert route.retry() is False and len(observed) == 2


def test_lost_reply_and_process_restart_reuse_the_original_exact_selection(
    tmp_path: Path,
) -> None:
    broker = Broker(tmp_path)
    broker.fail = True
    event = Event(
        "u1", "exception", "warning", "Judge evidence.", key="event-a", ts=1000
    )
    first = SelectedRoute("prefix", broker, lambda: ["original-conversation"])
    assert first.submit("u1", [event], "Evidence.") is None
    broker.fail = False
    resumed = SelectedRoute("prefix", broker, lambda: ["different-conversation"])
    assert resumed.retry() is False
    assert broker.calls[0] == broker.calls[1]
