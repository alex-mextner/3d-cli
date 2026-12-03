"""A failed operational pause notice keeps its full text until actual delivery."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from printer_ops.subscriptions import DeliveryState
from printer_ops.watch import CRITICAL, Event, severity_rank
from printer_ops.watch_sinks import TgSink
from test_printer_auto_pause import spaghetti
from test_printer_pause_routing import dispatcher
from test_private_pause_notice import PrivateAck


@pytest.mark.parametrize("outcome", ["paused", "pause_unverified", "failed"])
@pytest.mark.parametrize("private_ack", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_failed_pause_notice_survives_cooldown_and_late_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    outcome: str, private_ack: bool, restart: bool,
) -> None:
    for name in ("STATE", "DATA", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))
    d, printer, _ = dispatcher(monkeypatch, tmp_path, telegram=True)
    if outcome == "pause_unverified":
        printer.pause_takes_effect = False
    elif outcome == "failed":
        printer.status_error = RuntimeError("printer unavailable")
    sink = d.routes["tg"].sink
    assert isinstance(sink, TgSink) and isinstance(sink.ledger, DeliveryState)
    assert sink.ledger.path.is_relative_to(tmp_path)
    from printer_ops.printer_agent import agent_dir
    assert agent_dir("u1").is_relative_to(tmp_path)
    now, recovered = [100.0], [False]
    sent: list[list[str]] = []
    attempted: list[list[str]] = []

    def transport(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        attempted.append(argv)
        if recovered[0]:
            sent.append(argv)
        return subprocess.CompletedProcess(argv, 0 if recovered[0] else 1, "", "offline")

    sink.runner, sink.clock = transport, lambda: now[0]
    sink.ledger.admit("u1", severity_rank(CRITICAL), ["earlier_critical"], now[0], 600.0)
    if private_ack:
        d.add("u1", [PrivateAck()])
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"fixture-frame")
    source = spaghetti()
    source.data["frame"] = str(frame)
    received = d.process([source])
    if private_ack:
        d.fallback(received)
    assert len(attempted) == 2 and not sent
    assert len(sink._outbox().pending({"u1"})) == 1

    if restart:
        previous = sink
        sink = TgSink(runner=transport, clock=lambda: now[0])
        sink.ledger = previous.ledger
        sink.attach("u1", cooldown_s=600.0)
        d.routes["tg"].sink = sink
    recovered[0] = True
    now[0] = 150.0  # the ordinary cooldown is still active until t=700
    sink.maintain()
    assert len(sent) == 1
    text = sent[0][-1]
    assert "Delayed notice about u1: event" in text
    expected = {"paused": "Watcher PAUSED", "pause_unverified": "could not confirm", "failed": "could NOT pause"}
    assert expected[outcome] in text
    assert str(frame) in sent[0]
    sink.maintain()
    if restart:
        previous.maintain()
    d.fallback(received)
    assert len(sent) == 1, "an actual success must not repeat the same pause fact"


def test_delayed_notice_keeps_fact_when_original_frame_has_expired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from test_printer_auto_pause import FILE

    d, printer, _ = dispatcher(monkeypatch, tmp_path, telegram=True)
    sink = d.routes["tg"].sink
    assert isinstance(sink, TgSink) and sink.ledger is not None
    now, online = [100.0], [False]
    successful: list[list[str]] = []
    attempts: list[list[str]] = []

    def transport(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        attempts.append(argv)
        if not online[0] or "--photo" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "offline or expired photo")
        successful.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    sink.runner, sink.clock = transport, lambda: now[0]
    sink.ledger.admit("u1", severity_rank(CRITICAL), ["earlier_critical"], 100.0, 600.0)
    frame = tmp_path / "expired.jpg"
    frame.write_bytes(b"fixture-frame")
    event = spaghetti(frame=str(frame))
    d.process([event])
    assert printer.pauses == 1 and not successful
    frame.unlink()
    printer.filename, printer.state = "a-new-print.gcode", "printing"
    now[0], online[0] = 150.0, True  # ordinary cooldown is still active
    sink.maintain()
    assert len(successful) == 1 and len(successful[0]) == 2  # actual plain-text retry
    message = successful[0][-1]
    assert "Delayed notice about u1: event" in message
    assert FILE in message and "a-new-print.gcode" not in message
    assert "Watcher PAUSED" in message
    assert str(frame) in attempts[-2]
    assert printer.pauses == 1 and printer.state == "printing"
    count = len(attempts)
    sink.maintain()
    assert len(attempts) == count


def test_historical_pause_retry_does_not_cool_down_a_new_incident(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    d, printer, _ = dispatcher(monkeypatch, tmp_path, telegram=True)
    sink = d.routes["tg"].sink
    assert isinstance(sink, TgSink) and sink.ledger is not None
    now, online = [100.0], [False]
    sent: list[str] = []

    def transport(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if online[0]:
            sent.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0 if online[0] else 1, "", "offline")

    sink.runner, sink.clock = transport, lambda: now[0]
    sink.ledger.admit("u1", severity_rank(CRITICAL), ["old_incident"], now[0], 600.0)
    d.process([spaghetti()])
    assert printer.pauses == 1 and len(sink._outbox().pending({"u1"})) == 1
    now[0], online[0] = 1000.0, True
    sink.maintain()
    assert len(sent) == 1 and "Delayed notice" in sent[0]
    now[0] += 1.0
    sink.deliver([Event("u1", "heater_drift", CRITICAL, "A new heater fault", {}, key="new-fault")])
    assert len(sent) == 2 and "A new heater fault" in sent[1]
    assert printer.pauses == 1
