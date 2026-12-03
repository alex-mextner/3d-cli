"""Critical print protection must survive disabled messaging and read-only observers."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from printer_ops import auto_pause
from printer_ops.auto_pause import AutoPauser
from printer_ops.printer_agent import PrinterAgentSink, agent_dir
from printer_ops.subscriptions import Registry, SubscriptionSink, make
from printer_ops.watch import CRITICAL, WARNING, Event
from printer_ops.watch_sinks import LAST_RESORT, Dispatcher, Sink, TgSink, tg_frames
from test_printer_auto_pause import JOB, START, Clock, FakePrinter, device, spaghetti
from test_printer_subscribe import Fake, agents


class ReadOnlyObserver(Sink):
    name = "read-only-observer"
    agent = True

    def __init__(self, printer: FakePrinter) -> None:
        super().__init__()
        self.printer = printer
        self.states: list[str] = []

    def deliver(self, events: list[Event], suppressed: int = 0) -> None:
        self.states.append(self.printer.state)


def dispatcher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    telegram: bool = False,
    policy: str = "critical-only",
    dry_run: bool = False,
) -> tuple[Dispatcher, FakePrinter, list[list[str]]]:
    for name in ("CONFIG", "STATE", "DATA", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    printer, clock = FakePrinter(), Clock()
    def make_pauser(name: str) -> AutoPauser:
        return AutoPauser(
            name,
            adapter=lambda: printer,
            claim_dir=tmp_path / "claims",
            clock=clock,
            sleep=clock.sleep,
        )

    monkeypatch.setattr(auto_pause, "AutoPauser", make_pauser)
    dev = device(watch={
        "pause_without_agent": policy,
        "tg_fallback": telegram,
        "agent_fallback": False,
    })
    d = Dispatcher.for_devices([dev], dry_run=dry_run)
    sent: list[list[str]] = []

    def send(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sent.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    for route in d.routes.values():
        if isinstance(route.sink, TgSink):
            route.sink.runner = send
    return d, printer, sent


@pytest.mark.parametrize("telegram", [False, True])
@pytest.mark.parametrize("observer", [False, True])
def test_qualified_failure_pauses_before_notification_or_observer_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    telegram: bool,
    observer: bool,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path, telegram=telegram)
    reader = ReadOnlyObserver(printer)
    if observer:
        d.add("u1", [reader])
    d.process([spaghetti()])
    assert printer.state == "paused" and printer.pauses == 1
    claim = json.loads((tmp_path / "claims" / f"u1-{JOB}.json").read_text())
    assert claim["outcome"] == "paused" and claim["job_id"] == JOB
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    outcome = next(event for event in events if event["kind"] == "auto_pause")
    assert outcome["data"]["outcome"] == "paused"
    assert outcome["text"] == "watcher paused the print: the printer reports paused"
    if observer:
        assert reader.states == ["paused"]
    if not telegram or observer:
        assert sent == []
    else:
        assert len(sent) == 1 and "PAUSED" in sent[0][-1]


@pytest.mark.parametrize("dry_run,policy", [(True, "critical-only"), (False, "off")])
def test_dry_run_and_explicit_off_keep_the_printer_untouched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dry_run: bool,
    policy: str,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path, dry_run=dry_run, policy=policy)
    d.process([spaghetti()])
    assert printer.state == "printing" and printer.pauses == 0
    assert not (tmp_path / "claims").exists() and sent == []


@pytest.mark.parametrize("event", [
    spaghetti(severity=WARNING), spaghetti(q=0.01), spaghetti(ts=START - 1),
])
def test_notification_independence_does_not_relax_visual_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: Event
) -> None:
    d, printer, _ = dispatcher(monkeypatch, tmp_path)
    d.process([event])
    assert printer.state == "printing" and printer.pauses == 0
    assert not (tmp_path / "claims").exists()


def test_repeated_critical_events_keep_one_native_pause_per_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    d, printer, _ = dispatcher(monkeypatch, tmp_path, telegram=True)
    d.process([spaghetti()])
    printer.state = "printing"
    assert "tg" in d.routes
    d.fallback([spaghetti()])
    d.process([replace(spaghetti(), key="u1:vision_spaghetti:second")])
    assert printer.pauses == 1
    assert len(list((tmp_path / "claims").glob("*.json"))) == 1


@pytest.mark.parametrize("kinds,min_severity", [
    (["vision_*"], WARNING), ([], CRITICAL), (["vision_*"], CRITICAL),
])
def test_filtered_subscriber_receives_pause_context_without_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kinds: list[str], min_severity: str,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path, telegram=True)
    Registry().put(make(session="01a12cd6", printers=["u1"], kinds=kinds, min_severity=min_severity))
    live = Fake()
    d.routes["subscriptions"].sink = SubscriptionSink(runner=live, threaded=False)
    fallback = ReadOnlyObserver(printer)
    fallback.stage = LAST_RESORT
    d.add("u1", [fallback])
    event = spaghetti()
    event.data["boxes"] *= 1000  # Outcome text must survive subscription data truncation.
    delivered = d.process([event])
    assert printer.pauses == 1
    (send,) = live.sends()
    assert "the printer reports paused" in send[-1]
    trigger = next(e for e in delivered if e.kind == "vision_spaghetti")
    assert trigger.severity == CRITICAL and trigger.data["auto_pause"]["outcome"] == "paused"
    assert event.data.get("auto_pause") is None  # the producer's event is not mutated
    assert fallback.states == [] and sent == []


def test_outcome_only_subscriber_does_not_claim_trigger_or_repeat_pause_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path, telegram=True)
    Registry().put(make(session="01a12cd6", printers=["u1"], kinds=["auto_pause"]))
    live = Fake()
    d.routes["subscriptions"].sink = SubscriptionSink(runner=live, threaded=False)
    d.process([spaghetti()])
    assert printer.pauses == 1 and len(live.sends()) == 1
    assert len(sent) == 1 and "print looks like spaghetti" in sent[0][-1]
    assert "Watcher PAUSED" in sent[0][-1]


def test_temporary_agent_sees_pause_context_without_duplicate_audit_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    d, printer, _ = dispatcher(monkeypatch, tmp_path)
    live = Fake()
    temporary = agents(live)
    d.add("u1", [PrinterAgentSink(agents=temporary)])
    d.process([spaghetti()])
    temporary.join(30)
    assert printer.pauses == 1 and len(live.news()) == 1
    rows = [json.loads(line) for line in (agent_dir("u1") / "events.jsonl").read_text().splitlines()]
    assert sum(row["kind"] == "auto_pause" for row in rows) == 1
    assert "the printer reports paused" in " ".join(live.news()[0])


def test_telegram_preserves_comparison_evidence_instead_of_raw_duplicate(tmp_path: Path) -> None:
    overlay, raw, detached, comparison = [tmp_path / name for name in (
        "spaghetti.jpg", "spaghetti.raw.jpg", "detached.jpg", "comparison.jpg",
    )]
    for path in (overlay, raw, detached, comparison):
        path.write_bytes(b"jpeg")
    events = [
        replace(spaghetti(), data={"frame": str(overlay), "raw_frame": str(raw), "frames": [str(raw)]}),
        Event("u1", "vision_part_detached", CRITICAL, "detached", {
            "frame": str(detached), "evidence": str(comparison),
        }),
    ]
    assert tg_frames(events) == [str(overlay), str(detached), str(comparison)]


def test_crashed_pause_reaches_filtered_subscriber_without_unrelated_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path, telegram=True)
    Registry().put(make(session="01a12cd6", printers=["u1"], kinds=["vision_*"], min_severity=CRITICAL))
    live = Fake()
    d.routes["subscriptions"].sink = SubscriptionSink(runner=live, threaded=False)
    fallback = ReadOnlyObserver(printer)
    fallback.stage = LAST_RESORT
    d.add("u1", [fallback])
    def broken_claim(events: list[Event]) -> None:
        raise OSError("cannot flush claim")
    monkeypatch.setattr(d.emergency_pauses.pausers["u1"], "pause", broken_claim)
    d.process([spaghetti()])
    (send,) = live.sends()
    assert "automatic pause failed: OSError: cannot flush claim" in send[-1]
    assert printer.pauses == 0 and "watcher paused the print" not in send[-1]
    assert fallback.states == [] and sent == []


def test_same_frame_qualifying_finding_receives_outcome_through_its_own_filter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    d, printer, _ = dispatcher(monkeypatch, tmp_path)
    Registry().put(make(session="01a12cd6", printers=["u1"], kinds=["vision_part_detached"], min_severity=CRITICAL))
    live = Fake()
    d.routes["subscriptions"].sink = SubscriptionSink(runner=live, threaded=False)
    trigger = spaghetti(file=printer.filename)
    detached = replace(trigger, kind="vision_part_detached", key="u1:detach:frame", data={
        "file": trigger.data["file"], "confidence": "high",
    })
    delivered = d.process([trigger, detached])
    assert printer.pauses == 1
    (send,) = live.sends()
    assert "watcher paused the print: the printer reports paused" in send[-1]
    assert {event.kind for event in delivered} == {"vision_part_detached", "auto_pause"}
    rows = [json.loads(line) for line in (agent_dir("u1") / "events.jsonl").read_text().splitlines()]
    assert sum(row["kind"] == "auto_pause" for row in rows) == 1


@pytest.mark.parametrize("change", ["warning", "low_confidence", "older_frame", "different_file"])
def test_unrelated_finding_cannot_claim_another_pause_outcome(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str,
) -> None:
    d, printer, _ = dispatcher(monkeypatch, tmp_path)
    Registry().put(make(session="01a12cd6", printers=["u1"], kinds=["vision_part_detached"]))
    live = Fake()
    d.routes["subscriptions"].sink = SubscriptionSink(runner=live, threaded=False)
    trigger = spaghetti(file=printer.filename)
    unrelated = replace(trigger, kind="vision_part_detached", key="u1:detach:other", data={
        "file": trigger.data["file"], "confidence": "high",
    })
    if change == "warning":
        unrelated.severity = WARNING
    elif change == "low_confidence":
        unrelated.data["confidence"] = "low"
    elif change == "older_frame":
        unrelated.ts -= 1
    else:
        unrelated.data["file"] = "another-job.gcode"
    delivered = d.process([trigger, unrelated])
    assert printer.pauses == 1
    (send,) = live.sends()
    assert "watcher paused the print" not in send[-1]
    assert {event.kind for event in delivered} == {"vision_part_detached"}


@pytest.mark.parametrize("outcome", ["paused", "pause_unverified", "failed"])
def test_native_pause_outcome_requires_local_report_even_if_visual_finding_is_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str,
) -> None:
    d, printer, sent = dispatcher(monkeypatch, tmp_path)
    if outcome == "pause_unverified":
        printer.pause_takes_effect = False
    elif outcome == "failed":
        printer.status_error = RuntimeError("printer unavailable")
    Registry().put(make(session="01a12cd6", printers=["u1"], kinds=["vision_*"]))
    live = Fake()
    d.routes["subscriptions"].sink = SubscriptionSink(runner=live, threaded=False)
    delivered = d.process([spaghetti()])
    (send,) = live.sends()
    message = send[-1]
    event = next(event for event in delivered if event.kind == "vision_spaghetti")
    assert event.data["auto_pause"]["outcome"] == outcome
    assert "User-facing local sessions report here" in message
    assert "channel already authorized for your role" in message
    assert "False alarm: do not message the user." not in message
    assert "never resume or cancel automatically" in message
    assert sent == []


def test_dispatcher_fixture_isolates_persistent_audit_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    inherited = tmp_path / "inherited-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(inherited))
    case = tmp_path / "case"
    d, _, _ = dispatcher(monkeypatch, case)
    d.process([spaghetti()])
    audit = case / "data" / "3d-cli" / "printer-history" / "u1.jsonl"
    rows = [json.loads(line) for line in audit.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["key"] == "print.pause"
    assert not inherited.exists()
