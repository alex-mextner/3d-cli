"""Printer filters select recipients; the shared broker owns their delivery."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from printer_ops.agent_subscriptions import (
    BrokerReceiptError,
    Receipt,
    envelope,
    source_for,
)
from printer_ops.subscriptions import DeliveryState, Registry, SubscriptionSink, make
from printer_ops.watch import Event


class Broker:
    def __init__(self, status: str = "delivered", reason: str = "") -> None:
        self.delivery_status, self.reason = status, reason
        self.calls: list[tuple[str, list[Event], list[str]]] = []

    def deliver(
        self,
        printer: str,
        events: list[Event],
        message: str,
        *,
        recipients: Sequence[str],
        purpose: str = "observer",
    ) -> Receipt:
        self.calls.append((printer, events, list(recipients)))
        if self.delivery_status == "uncertain":
            raise BrokerReceiptError("The shared response was lost.")
        packet = envelope(
            printer,
            events,
            message,
            recipients=recipients,
            launch=False,
            purpose=purpose,
        )
        data: dict[str, Any] = {
            "reason": self.reason,
            "subscriber_ids": recipients,
            "protocol_version": 1,
            "durable": True,
            "status": self.delivery_status,
            "source": source_for(printer),
            "event_id": packet["event_id"],
            "digest": "a" * 64,
        }
        return Receipt(
            self.delivery_status,
            True,
            source_for(printer),
            packet["event_id"],
            "a" * 64,
            data,
        )

    def status(self, printer: str, event_id: str | None = None) -> dict[str, Any]:
        raise AssertionError("This fixture does not request receipt reconciliation.")


def fixture(
    tmp_path: Path, broker: Broker, *, dry_run: bool = False
) -> SubscriptionSink:
    registry = Registry(tmp_path / "subscriptions.yaml")
    registry.save(
        [
            make(
                session="observer-a",
                printers=["u1"],
                kinds=["vision_*"],
                min_severity="warning",
            ),
            make(
                session="observer-b",
                printers=["u1"],
                kinds=["exception"],
                min_severity="critical",
            ),
        ]
    )
    return SubscriptionSink(
        registry=registry,
        state=DeliveryState(tmp_path / "report.json"),
        broker=broker,
        dry_run=dry_run,
    )


def observations() -> list[Event]:
    return [
        Event("u1", "vision_noodle", "warning", "Judge a frame.", key="a", ts=1000),
        Event("u1", "exception", "critical", "Judge a heater fault.", key="b", ts=1001),
        Event("u1", "exception", "warning", "Filtered severity.", key="c", ts=1002),
        Event("k1se", "vision_noodle", "critical", "Other printer.", key="d", ts=1003),
    ]


def test_filtered_sessions_receive_only_their_selected_events_without_live_census(
    tmp_path: Path,
) -> None:
    broker = Broker()
    sink = fixture(tmp_path, broker)
    events = observations()
    assert sink.deliver(events) == events[:2]
    assert [
        (p, [e.key for e in evs], recipients) for p, evs, recipients in broker.calls
    ] == [
        ("u1", ["a"], ["observer-a"]),
        ("u1", ["b"], ["observer-b"]),
    ]


def test_durable_pending_is_held_without_claiming_endpoint_success(
    tmp_path: Path,
) -> None:
    broker = Broker("pending")
    sink = fixture(tmp_path, broker)
    event = observations()[0]
    assert sink.deliver([event]) == [event]
    rows = sink.state.read()["subscriptions"]
    assert all(not row.get("last_ts") for row in rows.values())
    assert not any(row.get("dead_since") for row in rows.values())


def test_lost_admission_response_never_falls_through_to_another_repair_or_human(
    tmp_path: Path,
) -> None:
    broker = Broker("uncertain")
    sink = fixture(tmp_path, broker)
    event = observations()[0]
    assert sink.deliver([event]) == [event]
    assert len(broker.calls) == 1
    assert not any(
        row.get("dead_since") for row in sink.state.read()["subscriptions"].values()
    )


def test_only_shared_positive_death_allows_domain_fallback(tmp_path: Path) -> None:
    broker = Broker("recorded", "explicit_recipients_dead")
    sink = fixture(tmp_path, broker)
    assert sink.deliver([observations()[0]]) == []
    row = next(iter(sink.state.read()["subscriptions"].values()))
    assert row["native_death_confirmed"] is True


def test_dry_run_never_calls_the_shared_cli_or_changes_profiles(tmp_path: Path) -> None:
    broker = Broker()
    sink = fixture(tmp_path, broker, dry_run=True)
    event = observations()[0]
    assert sink.deliver([event]) == [event]
    assert broker.calls == []


def test_late_endpoint_acceptance_updates_reporting_without_redelivery(
    tmp_path: Path,
) -> None:
    broker = Broker("pending")
    sink = fixture(tmp_path, broker)
    event = observations()[0]
    sink.deliver([event])
    _, action = sink.actions.intents("u1", "subscription-report")[0]
    reply = {
        "protocol_version": 1,
        "durable": True,
        "status": "delivered",
        "source": source_for("u1"),
        "event_id": action["packet"]["event_id"],
        "digest": "a" * 64,
    }
    sink._receipt_event("u1", reply)
    sink._receipt_event("u1", reply)
    assert len(broker.calls) == 1
    assert next(iter(sink.state.read()["subscriptions"].values()))["delivered"] == 1


def test_pending_one_shot_is_consumed_only_after_exact_ack_and_not_after_rearm(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "printer_ops.subscriptions.bed_free_message", lambda event, sub: "Bed result."
    )
    broker = Broker("pending")
    sink = fixture(tmp_path, broker)
    original = make(
        session="observer-a",
        printers=["u1"],
        on="bed-free",
        once=True,
        created="generation-one",
    )
    sink.registry.put(original)
    event = Event(
        "u1", "bed_free", "info", "Bed empty.", {"bed": "empty"}, key="bed-a", ts=1000
    )
    assert sink._send_bed_free(original, event) is False
    _, action = sink.actions.intents("u1", "bed-free")[0]
    updated = make(
        session="observer-a",
        printers=["u1"],
        on="bed-free",
        once=True,
        created="generation-two",
    )
    sink.registry.put(updated)
    sink._receipt_event(
        "u1",
        {
            "protocol_version": 1,
            "durable": True,
            "status": "delivered",
            "source": source_for("u1"),
            "event_id": action["packet"]["event_id"],
            "digest": "a" * 64,
        },
    )
    assert any(
        sub.on == "bed-free" and sub.created == "generation-two"
        for sub in sink.registry.load()
    )
