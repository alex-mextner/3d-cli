"""Shared loss events require durable, fresh domain decisions before ACK."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from errors import ThreeDError
from printer_ops.agent_coordinator import PrinterBroker
from printer_ops.agent_subscriptions import BrokerReceiptError, source_for
from printer_ops.watch import Event


class CLI:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.events: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        source = argv[argv.index("--source") + 1]
        reply: dict[str, Any] = {"protocol_version": 1, "source": source}
        if argv[1] == "watch-ack":
            reply.update(
                status="acknowledged", event_id=argv[argv.index("--event-id") + 1]
            )
        else:
            packet = json.loads(Path(argv[argv.index("--event-file") + 1]).read_text())
            self.events.append(packet)
            reply.update(
                status="pending",
                durable=True,
                event_id=packet["event_id"],
                digest="a" * 64,
            )
        return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")


def loss() -> dict[str, Any]:
    return {
        "protocol_version": 1,
        "type": "subscriber_lost",
        "source": source_for("u1"),
        "event_id": "loss-abc",
        "session_id": "observer-a",
        "reason": "process_exited",
        "observed_at": "2026-11-23T13:00:00+00:00",
    }


def test_positive_loss_records_new_revision_before_ack_and_never_replays_it(
    tmp_path: Path,
) -> None:
    cli = CLI()
    broker = PrinterBroker(
        root=tmp_path,
        runner=cli,
        prepare=lambda _: None,
        probe=lambda _: {"state": "paused"},
    )
    broker.configure("u1", False)
    original = Event(
        "u1", "state", "warning", "Paused.", {"to": "paused"}, key="paused", ts=1000
    )
    broker.publish("u1", [original], original.text, launch=False)
    observed = []

    def route(events: list[Event]) -> None:
        assert broker.journal.decision("loss-abc") is not None
        observed.extend(events)
        broker.publish(
            "u1",
            events,
            "Judge fresh evidence.",
            launch=events[0].data["_agent_launch_if_vacant"],
        )

    broker.dispatch = route
    broker.message("u1", loss())
    assert len(observed) == 1
    assert cli.calls[-1][1] == "watch-ack"
    assert len(cli.events) == 2
    assert cli.events[-1]["launch_if_vacant"] is False
    assert cli.events[0]["event_id"] != cli.events[1]["event_id"]
    broker.message("u1", loss())
    assert len(observed) == 1 and len(cli.events) == 2


def test_unknown_device_status_keeps_loss_unacknowledged(tmp_path: Path) -> None:
    cli = CLI()
    broker = PrinterBroker(
        root=tmp_path, runner=cli, prepare=lambda _: None, probe=lambda _: None
    )
    original = Event("u1", "state", "warning", "Paused.", key="paused", ts=1000)
    broker.publish("u1", [original], original.text)
    broker.message("u1", loss())
    assert all(call[1] != "watch-ack" for call in cli.calls)
    assert broker.journal.decision("loss-abc") is None


def test_ready_with_retained_loss_never_starts_a_second_revision(
    tmp_path: Path,
) -> None:
    cli = CLI()
    broker = PrinterBroker(
        root=tmp_path,
        runner=cli,
        prepare=lambda _: None,
        probe=lambda _: {"state": "paused"},
    )
    original = Event("u1", "state", "warning", "Paused.", key="paused", ts=1000)
    broker.publish("u1", [original], original.text)
    broker.message(
        "u1",
        {
            "protocol_version": 1,
            "type": "ready",
            "source": source_for("u1"),
            "native_state": "vacant",
            "loss_pending": True,
            "authority_id": "fixture",
            "revision": "rev1",
            "observed_at": "2026-11-23T13:00:00+00:00",
        },
    )
    assert len(cli.events) == 1


def test_recovered_loss_closes_interest_without_sending_to_any_observer(
    tmp_path: Path,
) -> None:
    cli = CLI()
    broker = PrinterBroker(
        root=tmp_path,
        runner=cli,
        prepare=lambda _: None,
        probe=lambda _: {"state": "complete"},
    )
    original = Event("u1", "state", "warning", "Paused.", key="paused", ts=1000)
    broker.publish("u1", [original], original.text)
    broker.message("u1", loss())
    assert cli.events[-1]["phase"] == "recovered"
    assert cli.calls[-2][1] == "deliver"
    assert "--recipient" not in cli.calls[-2]
    assert cli.calls[-1][1] == "watch-ack"


def test_profile_failure_keeps_original_unadmitted_event_for_bounded_retry(
    tmp_path: Path,
) -> None:
    cli = CLI()

    def unavailable(_: str) -> None:
        raise ThreeDError("The trusted profile is unavailable.")

    broker = PrinterBroker(root=tmp_path, runner=cli, prepare=unavailable)
    broker.configure("u1", True)
    event = Event("u1", "state", "warning", "Paused.", key="paused", ts=1000)
    with pytest.raises(BrokerReceiptError) as failure:
        broker.publish("u1", [event], event.text)
    assert failure.value.retained is True and cli.calls == []
    (pending,) = broker.journal.pending("u1")
    original_id = pending["packet"]["event_id"]
    assert (
        broker._retry_pending() is True
    )  # no uncaught error may kill producer retries
    broker.prepare = lambda _: None
    assert broker._retry_pending() is False
    assert [packet["event_id"] for packet in cli.events] == [original_id]
    assert broker.journal.pending("u1") == []
