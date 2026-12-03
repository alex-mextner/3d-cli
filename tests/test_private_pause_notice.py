"""A private temporary agent's ACK is not a user-facing pause notification."""
from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from printer_ops.printer_agent import PrinterAgentSink
from printer_ops.subscriptions import DeliveryState
from printer_ops.watch import Event
from printer_ops.watch_sinks import LAST_RESORT, Sink, TgSink
from test_printer_auto_pause import spaghetti
from test_printer_pause_routing import dispatcher
from test_printer_subscribe import Fake, agents


@pytest.mark.parametrize("telegram", [False, True])
@pytest.mark.parametrize("outcome", ["paused", "pause_unverified", "failed"])
def test_private_ack_does_not_hide_native_outcome_from_configured_human_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, telegram: bool, outcome: str,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path, telegram=telegram)
    if outcome == "pause_unverified":
        printer.pause_takes_effect = False
    elif outcome == "failed":
        printer.status_error = RuntimeError("printer unavailable")
    live = Fake()
    temporary = agents(live)
    d.add("u1", [PrinterAgentSink(agents=temporary)])
    source = spaghetti()
    source.data["boxes"] *= 1000
    received = d.process([source])
    temporary.join(10)
    event = next(e for e in received if e.kind == "vision_spaghetti")
    assert event.data["auto_pause"]["outcome"] == outcome
    assert len(live.news()) == 1
    assert len(sent) == int(telegram)
    if telegram:
        assert event.data["auto_pause"]["notification_route"] == "tg"
        assert "Native pause notice delivered via tg" in " ".join(live.news()[0])
        if outcome == "paused":
            assert "Watcher PAUSED" in sent[0][-1]
        elif outcome == "pause_unverified":
            assert "could not confirm" in sent[0][-1] and "Watcher PAUSED" not in sent[0][-1]
        else:
            assert "could NOT pause" in sent[0][-1] and "Watcher PAUSED" not in sent[0][-1]
        d.fallback([event])  # a later private-agent handback must not repeat the same notice
        assert len(sent) == 1
    else:
        assert "notification_route" not in event.data["auto_pause"]
    assert "auto_pause" not in source.data


def test_successful_native_notice_is_once_per_claimed_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path, telegram=True)
    live = Fake()
    temporary = agents(live)
    d.add("u1", [PrinterAgentSink(agents=temporary)])
    d.process([spaghetti()])
    temporary.join(10)
    printer.state = "printing"
    d.process([replace(spaghetti(), key="u1:second-qualified-event")])
    temporary.join(10)
    assert printer.pauses == 1 and len(sent) == 1


def test_failed_human_notice_never_claims_delivery_to_private_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    d, _, _ = dispatcher(monkeypatch, tmp_path, telegram=True)
    state = DeliveryState()
    state.admit("u1", 1, ["earlier_warning"], 100.0, 600.0)
    limiter_before = state.read()["limiter"]
    calls: list[list[str]] = []
    def reject(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "delivery unavailable")
    for route in d.routes.values():
        if isinstance(route.sink, TgSink):
            route.sink.runner = reject
    live = Fake()
    temporary = agents(live)
    d.add("u1", [PrinterAgentSink(agents=temporary)])
    received = d.process([spaghetti()])
    temporary.join(10)
    event = next(e for e in received if e.kind == "vision_spaghetti")
    assert len(calls) == 2  # tagged attempt and the existing plain-text retry
    assert state.read()["limiter"] == limiter_before
    assert "notification_route" not in event.data["auto_pause"]
    assert "Native pause notice delivered" not in " ".join(live.news()[0])


class PrivateAck(Sink):
    name = "private-ack"
    stage = LAST_RESORT
    agent = True

    def deliver(self, events: list[Event], suppressed: int = 0) -> None:
        pass


@pytest.mark.parametrize("broken", ["bump", "note_sent"])
def test_delivered_native_notice_keeps_receipt_when_bookkeeping_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: str,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path, telegram=True)
    sink = d.routes["tg"].sink
    assert isinstance(sink, TgSink) and sink.ledger is not None
    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("bookkeeping unavailable")
    monkeypatch.setattr(sink.ledger, broken, fail)
    d.add("u1", [PrivateAck()])
    received = d.process([spaghetti()])
    event = next(e for e in received if e.kind == "vision_spaghetti")
    d.fallback([event])
    assert printer.pauses == 1 and len(sent) == 1
    assert event.data["auto_pause"]["notification_route"] == "tg"
    assert sink.stats.failed == 0
