"""Printer policy owns routing; the shared broker owns delivery and workers."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from printer_ops.watch import Event
from printer_ops.agent_subscriptions import (
    AgentSubscriptions,
    BrokerReceiptError,
    canonical,
    envelope,
    source_for,
)


class BrokerCLI:
    def __init__(self, *, status: str = "pending", durable: bool = True) -> None:
        self.status = status
        self.durable = durable
        self.calls: list[list[str]] = []
        self.events: list[dict[str, Any]] = []

    def __call__(
        self, argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        event = (
            json.loads(Path(argv[argv.index("--event-file") + 1]).read_text())
            if "--event-file" in argv
            else {"event_id": argv[argv.index("--event-id") + 1]}
        )
        self.events.append(event)
        source = argv[argv.index("--source") + 1]
        result: dict[str, Any] = {
            "protocol_version": 1,
            "status": self.status,
            "durable": self.durable,
            "source": source,
            "event_id": event["event_id"],
            "digest": "a" * 64,
            "received_at": "2026-11-23T12:00:00+00:00",
            "subscriber_ids": [],
            "receipt_id": None,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")


def event(kind: str = "exception", severity: str = "warning") -> Event:
    return Event(
        "printer-a",
        kind,
        severity,
        "A detector needs a decision.",
        {"frame": "/fixture/frame.png", "confidence": 0.83},
        key="job:exception",
        ts=1795430000,
    )


def test_filtered_delivery_is_durable_and_never_becomes_publish(tmp_path: Path) -> None:
    cli = BrokerCLI()
    bridge = AgentSubscriptions(root=tmp_path, runner=cli, prepare=lambda _: None)
    first = bridge.deliver(
        "printer-a",
        [event()],
        "Filtered observations.",
        recipients=["session-b", "session-a"],
    )
    second = bridge.deliver(
        "printer-a",
        [event()],
        "Filtered observations.",
        recipients=["session-a", "session-b"],
    )
    assert first.durable and not first.delivered
    assert second.event_id == first.event_id
    assert all(call[1] == "deliver" for call in cli.calls)
    assert cli.events[0] == cli.events[1]
    assert cli.events[0]["launch_if_vacant"] is False
    assert "--recipient" in cli.calls[0]
    assert "Filtered observations." not in cli.calls[0]
    assert not list(tmp_path.rglob("*.json"))  # shared admission owns the payload now


def test_repair_and_observer_events_have_different_stable_identities(
    tmp_path: Path,
) -> None:
    cli = BrokerCLI()
    bridge = AgentSubscriptions(root=tmp_path, runner=cli, prepare=lambda _: None)
    observed = bridge.deliver(
        "printer-a", [event()], "Evidence.", recipients=["session-a"]
    )
    repaired = bridge.publish("printer-a", [event()], "Evidence.", launch=False)
    assert observed.event_id != repaired.event_id
    assert cli.calls[-1][1] == "publish"
    assert cli.events[-1]["launch_if_vacant"] is False


def test_unconfirmed_durable_admission_does_not_release_the_producer(
    tmp_path: Path,
) -> None:
    cli = BrokerCLI(durable=False)
    bridge = AgentSubscriptions(root=tmp_path, runner=cli, prepare=lambda _: None)
    with pytest.raises(BrokerReceiptError):
        bridge.publish("printer-a", [event()], "Evidence.")
    assert list(tmp_path.rglob("*.json"))


def test_source_names_remain_stable_and_within_native_contract() -> None:
    assert source_for("u1") == "3d-printer-u1"
    first = source_for("printer-" + "x" * 100)
    assert len(first) <= 64
    assert first == source_for("printer-" + "x" * 100)
    assert first != source_for("printer-" + "y" * 100)


def test_unknown_protocol_never_counts_as_durable_admission(tmp_path: Path) -> None:
    def unknown(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = BrokerCLI()(argv, **kwargs)
        reply = json.loads(result.stdout)
        reply["protocol_version"] = 2
        return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")

    bridge = AgentSubscriptions(root=tmp_path, runner=unknown, prepare=lambda _: None)
    with pytest.raises(BrokerReceiptError):
        bridge.publish("printer-a", [event()], "Evidence.")


def test_explicit_recipient_limit_is_checked_before_any_effect(tmp_path: Path) -> None:
    cli = BrokerCLI()
    bridge = AgentSubscriptions(root=tmp_path, runner=cli, prepare=lambda _: None)
    with pytest.raises(BrokerReceiptError):
        bridge.deliver(
            "printer-a",
            [event()],
            "Evidence.",
            recipients=[f"session-{n}" for n in range(65)],
        )
    assert cli.calls == []


def test_receipt_version_is_not_a_boolean(tmp_path: Path) -> None:
    def boolean(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = BrokerCLI()(argv, **kwargs)
        reply = json.loads(result.stdout)
        reply["protocol_version"] = True
        return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")

    bridge = AgentSubscriptions(root=tmp_path, runner=boolean, prepare=lambda _: None)
    with pytest.raises(BrokerReceiptError):
        bridge.publish("printer-a", [event()], "Evidence.")


def test_large_unicode_evidence_is_bounded_and_omissions_are_explicit() -> None:
    events = [
        Event(
            "printer-a",
            "exception",
            "warning",
            "Предупреждение " * 2000,
            {"reason": "причина " * 2000, "frames": ["/frames/" + "x" * 1100]},
            key=f"event-{n}",
            ts=1795430000 + n,
        )
        for n in range(200)
    ]
    packet = envelope(
        "printer-a", events, "Описание " * 5000, recipients=None, launch=True
    )
    assert len(canonical(packet).encode()) < 32_768
    assert packet["observation_count"] == 200
    assert packet["omitted_observations"] == 200 - len(packet["observations"])
    assert all(
        row["frames"] == [] and row["omitted_frames"] == 1
        for row in packet["observations"]
    )
    assert packet["observations"][0]["key"] == "event-199"
    altered = [
        *events[:-1],
        Event(
            "printer-a",
            "exception",
            "warning",
            events[-1].text + "tail",
            events[-1].data,
            key=events[-1].key,
            ts=events[-1].ts,
        ),
    ]
    changed = envelope(
        "printer-a", altered, "Описание " * 5000, recipients=None, launch=True
    )
    assert changed["event_id"] != packet["event_id"]
