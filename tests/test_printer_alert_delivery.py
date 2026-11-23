"""Domain alert-chain regressions over shared durable delivery (#784).

Native spawning, fencing and transport acknowledgement tests now belong to the
shared/native brokers. These tests retain printer filtering, uncertain-admission
holding, positive-death fallback, physical pause ordering, dry-run refusal and
Telegram cooldown behavior, using explicit fake broker responses only.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from errors import UsageError
from printer_ops import auto_pause, printer_agent, subscriptions, watch_run, watch_sinks
from printer_ops.agent_subscriptions import (
    AgentSubscriptions,
    BrokerReceiptError,
    Receipt,
    envelope,
    source_for,
)
from printer_ops.printer_agent import PrinterAgents, PrinterAgentSink, agent_dir
from printer_ops.subscriptions import DeliveryState, Registry, SubscriptionSink, make
from printer_ops.watch import CRITICAL, WARNING, Event
from printer_ops.watch_sinks import (
    FALLBACK,
    Dispatcher,
    OmpLive,
    TgSink,
    refuse_dry_run_service,
    stderr_is_journal,
)
from test_printer_subscribe import noodle

OTHER = {
    "pid": 14610,
    "sessionId": "observer-other",
    "cwd": "/fixture",
    "title": "Other task",
}


@pytest.fixture()
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var, sub in (
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_DATA_HOME", "data"),
    ):
        monkeypatch.setenv(var, str(tmp_path / sub))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def subscribe(session: str = "01a12cd6", **kw: Any) -> subscriptions.Subscription:
    return Registry().put(make(session=session, printers=["u1"], **kw))[0]


def frame_file(xdg: Path) -> str:
    frame = xdg / "u1-spaghetti.jpg"
    frame.write_bytes(b"\xff\xd8 not a real jpeg")
    return str(frame)


class Tg:
    """The `tg` CLI: records every call; `fail` = the first N calls exit 1."""

    def __init__(self, fail: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if self.fail > 0:
            self.fail -= 1
            return subprocess.CompletedProcess(cmd, 1, "", "tg: refused")
        return subprocess.CompletedProcess(cmd, 0, "OK tg#1", "")


class Broker:
    """The shared service response, with no fake worker or private launch state."""

    def __init__(
        self, *, repair: str = "delivered", observer: str = "delivered"
    ) -> None:
        self.repair, self.observer = repair, observer
        self.calls: list[tuple[str, dict[str, Any], list[str] | None]] = []
        self.dead = {"deadbeef", "cafef00d"}

    def _reply(
        self,
        printer: str,
        events: list[Event],
        message: str,
        *,
        recipients: list[str] | None,
        purpose: str,
        status: str,
    ) -> Receipt:
        packet = envelope(
            printer,
            events,
            message,
            recipients=recipients,
            launch=recipients is None,
            purpose=purpose,
        )
        self.calls.append(
            ("publish" if recipients is None else "deliver", packet, recipients)
        )
        if status == "uncertain":
            raise BrokerReceiptError(
                "The shared admission response was lost.", retained=True
            )
        reason = (
            "explicit_recipients_dead"
            if recipients and all(r in self.dead for r in recipients)
            else ""
        )
        if reason:
            status = "recorded"
        data = {
            "protocol_version": 1,
            "durable": True,
            "source": source_for(printer),
            "event_id": packet["event_id"],
            "digest": "a" * 64,
            "status": status,
            "reason": reason,
        }
        return AgentSubscriptions._receipt(data, packet)

    def deliver(
        self,
        printer: str,
        events: list[Event],
        message: str,
        *,
        recipients: Sequence[str],
        purpose: str = "observer",
    ) -> Receipt:
        return self._reply(
            printer,
            events,
            message,
            recipients=list(recipients),
            purpose=purpose,
            status=self.observer,
        )

    def publish(
        self, printer: str, events: list[Event], message: str, **kwargs: Any
    ) -> Receipt:
        return self._reply(
            printer,
            events,
            message,
            recipients=None,
            purpose="repair",
            status=self.repair,
        )

    def status(self, printer: str, event_id: str | None = None) -> dict[str, Any]:
        return {
            "protocol_version": 1,
            "source": source_for(printer),
            "owned": {"state": "absent", "owned": False},
        }

    def retire(self, printer: str) -> dict[str, Any]:
        return {"protocol_version": 1, "source": source_for(printer), "status": "held"}


class Chain:
    """Real domain routing with a fake shared authority and fake Telegram sink."""

    def __init__(
        self,
        run: Broker,
        *,
        tg: Tg | None = None,
        clock: list[float] | None = None,
        pauser: Any = None,
    ) -> None:
        self.run, self.tg, self.state = run, tg or Tg(), DeliveryState()
        self.agents = PrinterAgents(broker=run, state=self.state)
        self.now = [1000.0]
        self.tg_sink = TgSink(runner=self.tg, clock=lambda: self.now[0])
        self.tg_sink.ledger = self.state
        self.d = Dispatcher(dedup_s=0)
        self.d.add(
            "u1",
            [
                SubscriptionSink(broker=run, state=self.state),
                PrinterAgentSink(agents=self.agents),
                self.tg_sink,
            ],
        )
        self.tg_sink.attach("u1", pauser=pauser)

    def process(self, *events: Event) -> list[Event]:
        return self.d.process(list(events))

    def counters(self) -> dict[str, int]:
        return dict(self.state.read()["counters"].get("u1", {}))


def test_live_subscriber_gets_one_shared_delivery_without_fallback(xdg: Path) -> None:
    subscribe()
    chain = Chain(Broker())
    assert chain.process(noodle(frame_file(xdg)))
    assert [(kind, recipients) for kind, _, recipients in chain.run.calls] == [
        ("deliver", ["01a12cd6"])
    ]
    assert chain.tg.calls == [] and chain.counters() == {}


def test_dead_and_live_selection_keeps_each_domains_recipient_scope(xdg: Path) -> None:
    dead, live = subscribe("deadbeef"), subscribe()
    chain = Chain(Broker())
    assert chain.process(noodle())
    assert all(kind == "deliver" for kind, _, _ in chain.run.calls)
    rows = chain.state.read()["subscriptions"]
    assert rows[dead.id]["native_death_confirmed"] is True
    assert rows[live.id]["delivered"] == 1
    assert chain.tg.calls == []


def test_positive_death_routes_one_separate_repair_event_with_evidence(
    xdg: Path,
) -> None:
    subscribe("deadbeef")
    chain = Chain(Broker())
    frame = frame_file(xdg)
    assert chain.process(noodle(frame))
    assert [kind for kind, _, _ in chain.run.calls] == ["deliver", "publish"]
    observer, repair = [packet for _, packet, _ in chain.run.calls]
    assert observer["event_id"] != repair["event_id"]
    assert repair["observations"][0]["frames"] == [frame]
    assert repair["launch_if_vacant"] is True
    assert chain.tg.calls == []


@pytest.mark.parametrize("status", ["pending", "uncertain"])
def test_unconfirmed_observer_holds_work_without_second_worker_or_human(
    xdg: Path, status: str
) -> None:
    subscribe()
    chain = Chain(Broker(observer=status))
    assert chain.process(noodle())
    assert len(chain.run.calls) == 1 and chain.run.calls[0][0] == "deliver"
    assert chain.tg.calls == []
    assert all(
        not row.get("last_ts") for row in chain.state.read()["subscriptions"].values()
    )


@pytest.mark.parametrize("status", ["pending", "launched", "uncertain"])
def test_shared_startup_or_reconciliation_remains_owned_and_silent(
    xdg: Path, status: str
) -> None:
    chain = Chain(Broker(repair=status))
    assert chain.process(noodle())
    assert [kind for kind, _, _ in chain.run.calls] == ["publish"]
    assert chain.tg.calls == []


def test_confirmed_unhandled_event_preserves_existing_telegram_policy(
    xdg: Path,
) -> None:
    chain = Chain(Broker(repair="recorded"))
    chain.process(noodle(frame_file(xdg), sev=CRITICAL))
    assert len(chain.tg.calls) == 1
    assert chain.tg.calls[0][:3] == ["tg", "--tag", "problem"]
    assert "--photo" in chain.tg.calls[0]
    assert chain.counters()["fallback_tg_sent"] == 1


def test_ordinary_deliveries_do_not_run_private_liveness_census(
    xdg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribe()

    def refused(self: Any) -> list[Any]:
        raise AssertionError("Healthy delivery must not census sessions.")

    monkeypatch.setattr(OmpLive, "sessions", refused)
    broker = Broker()
    sink = SubscriptionSink(broker=broker)
    assert sink.deliver([noodle()])
    assert sink.deliver([noodle(sev=CRITICAL)])
    assert len(broker.calls) == 2


def test_shared_receipt_identity_is_required_for_domain_acceptance() -> None:
    packet = {"source": source_for("u1"), "event_id": "original-event"}
    good = {
        "protocol_version": 1,
        "durable": True,
        "status": "delivered",
        **packet,
        "digest": "a" * 64,
    }
    assert AgentSubscriptions._receipt(good, packet).delivered
    patches: list[dict[str, Any]] = [
        {"source": "foreign"},
        {"event_id": "other"},
        {"durable": False},
        {"digest": ""},
        {"protocol_version": True},
    ]
    for patch in patches:
        with pytest.raises(BrokerReceiptError):
            AgentSubscriptions._receipt({**good, **patch}, packet)


def test_tg_text_survives_a_refused_photo_or_tag(xdg: Path) -> None:
    tg = Tg(fail=1)
    sink = TgSink(runner=tg)
    sink.deliver([noodle(frame_file(xdg), sev=CRITICAL)])
    assert (
        len(tg.calls) == 2 and "--photo" in tg.calls[0] and "--photo" not in tg.calls[1]
    )
    assert tg.calls[1][0] == "tg" and tg.calls[1][1].startswith(
        "u1: possible spaghetti"
    )


def test_a_dead_tg_is_counted_and_raised_never_swallowed(xdg: Path) -> None:
    state = DeliveryState()
    sink = TgSink(runner=Tg(fail=9))
    sink.ledger = state
    with pytest.raises(RuntimeError, match="plain retry: tg exit 1"):
        sink.deliver([noodle()])
    assert state.read()["counters"]["u1"] == {"fallback_tg_failed": 1}


def test_tg_sends_at_most_three_frames_that_exist(xdg: Path) -> None:
    frames = []
    for i in range(5):
        p = xdg / f"f{i}.jpg"
        p.write_bytes(b"x")
        frames.append(str(p))
    e = Event(
        "u1",
        "vision_part_detached",
        CRITICAL,
        "u1: detached",
        {"frames": [*frames, str(xdg / "gone.jpg")]},
    )
    assert watch_sinks.tg_frames([e]) == frames[:3]


def test_omplive_status_is_bounded_and_drops_non_hosts() -> None:
    seen: dict[str, Any] = {}

    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kw)
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps([{"pid": 1, "sessionId": "a"}, "junk", 3]), ""
        )

    assert OmpLive(runner=run).sessions() == [{"pid": 1, "sessionId": "a"}]
    assert seen["timeout"] == OmpLive.STATUS_TIMEOUT_S <= 10.0

    def hang(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    with pytest.raises(RuntimeError, match="did not answer within 10 s"):
        OmpLive(runner=hang).sessions()
    with pytest.raises(RuntimeError, match="printed no JSON"):
        OmpLive(
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "<html>", "")
        ).sessions()


# ---- stale subscriptions: dead_since, prune, listing ------------------------------------------


def test_old_death_receipt_never_removes_a_potentially_resumed_subscription(
    xdg: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old, fresh = subscribe("deadbeef"), subscribe("cafef00d")
    state = DeliveryState()
    now = 10_000_000.0
    state.mark_dead(old.id, now - 4 * 86400)
    state.update(
        lambda data: data["subscriptions"][old.id].update(native_death_confirmed=True)
    )
    state.mark_dead(fresh.id, now - 1 * 86400)
    sink = SubscriptionSink(broker=Broker(), clock=lambda: now)
    sink.maintain()
    assert [s.id for s in Registry().load()] == [old.id, fresh.id]
    assert "pruned" not in capsys.readouterr().err
    data = state.read()
    assert data["pruned"] == [] and old.id in data["subscriptions"]


def test_prune_after_days_is_configurable_off_and_survives_registry_edits(
    xdg: Path,
) -> None:
    sub = subscribe("deadbeef")
    reg = Registry()
    assert reg.prune_after_days() == 3.0
    reg.path.write_text(reg.path.read_text() + "prune_after_days: 0\n")
    subscribe("cafef00d")  # a registry edit must keep the key
    assert (
        "prune_after_days: 0" in reg.path.read_text() and reg.prune_after_days() == 0.0
    )
    now = 10_000_000.0
    DeliveryState().mark_dead(sub.id, now - 30 * 86400)
    SubscriptionSink(broker=Broker(), clock=lambda: now).maintain()
    assert sub.id in [s.id for s in Registry().load()]  # 0 = never
    reg.path.write_text(
        reg.path.read_text().replace("prune_after_days: 0", "prune_after_days: -1")
    )
    with pytest.raises(subscriptions.RegistryError, match="prune_after_days"):
        reg.load()


def test_a_session_that_comes_back_is_no_longer_dead(xdg: Path) -> None:
    sub = subscribe()
    state = DeliveryState()
    state.mark_dead(sub.id, 5.0)
    SubscriptionSink(broker=Broker(), state=state).deliver(
        [noodle()]
    )  # MAIN is live again
    assert "dead_since_ts" not in state.read()["subscriptions"][sub.id]


def test_a_failing_bridge_never_marks_anything_dead_or_prunes(xdg: Path) -> None:
    sub = subscribe()

    def broken(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "down")

    state = DeliveryState()
    state.mark_dead(sub.id, 1.0)
    SubscriptionSink(runner=broken, state=state, clock=lambda: 9e9).maintain()
    assert [s.id for s in Registry().load()] == [
        sub.id
    ]  # cannot tell who is live: nothing is pruned


def test_subscriptions_list_flags_dead_entries_and_shows_the_chain_counters(
    xdg: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = subscribe("deadbeef")
    state = DeliveryState()
    state.mark_dead(sub.id, 1.0)
    state.update(
        lambda data: data["subscriptions"][sub.id].update(native_death_confirmed=True)
    )
    state.bump("u1", "subscriber_dead", 3)
    state.bump("u1", "agent_start_failed")

    class DeadHere(OmpLive):  # the real class, so OmpLive.resolve still exists
        def __init__(self) -> None:
            super().__init__(
                runner=lambda cmd, **kw: subprocess.CompletedProcess(
                    cmd, 0, json.dumps([OTHER]), ""
                )
            )

    monkeypatch.setattr(subscriptions, "OmpLive", DeadHere)
    assert subscriptions.run("subscriptions", []) == 0
    out = capsys.readouterr().out
    assert (
        "ownership is unknown" in out
        and "Historical recipient loss:" in out
        and "retained until explicit removal" in out
    )
    assert "delivery failures u1: agent_start_failed 1, subscriber_dead 3" in out


def test_agent_list_shows_the_chain_counters_even_with_no_agent_running(
    xdg: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    DeliveryState().bump("u1", "fallback_tg_sent", 2)
    assert printer_agent.run(["list"]) == 0
    out = capsys.readouterr().out
    assert (
        "no temporary printer agents" in out
        and "delivery failures u1: fallback_tg_sent 2" in out
    )
    assert printer_agent.run(["list", "--json"]) == 0


# ---- a service never holds alerts --------------------------------------------------------------


def test_stderr_is_journal_needs_the_descriptor_to_match(tmp_path: Path) -> None:
    f = tmp_path / "stream"
    f.write_text("")
    fd = os.open(f, os.O_WRONLY)
    try:
        st = os.fstat(fd)
        assert (
            stderr_is_journal({"JOURNAL_STREAM": f"{st.st_dev}:{st.st_ino}"}, fd)
            is True
        )
        assert (
            stderr_is_journal({"JOURNAL_STREAM": f"{st.st_dev}:{st.st_ino + 1}"}, fd)
            is False
        )  # inherited, not ours
        assert stderr_is_journal({}, fd) is False
        assert stderr_is_journal({"JOURNAL_STREAM": "garbage"}, fd) is False
    finally:
        os.close(fd)


def test_dry_run_is_refused_when_stderr_is_the_journal(
    xdg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = {
        "sinks": {"stdout": True, "exec": [], "steer": [], "tg_fallback": True},
        "min_severity": "info",
        "dedup_s": 0.0,
    }
    monkeypatch.setattr(watch_sinks, "stderr_is_journal", lambda *a, **k: True)
    with pytest.raises(UsageError, match="this process is a service") as exc:
        Dispatcher().add_settings("u1", settings, dry_run=True)
    assert any("Remove --dry-run" in r for r in exc.value.remediation)
    with pytest.raises(UsageError):
        refuse_dry_run_service()
    Dispatcher().add_settings(
        "u1", settings, dry_run=False
    )  # a real delivery is never refused
    monkeypatch.setattr(watch_sinks, "stderr_is_journal", lambda *a, **k: False)
    Dispatcher().add_settings(
        "u1", settings, dry_run=True
    )  # a terminal dry run is fine


def test_a_refused_dry_run_service_tells_the_user_once_an_hour(
    xdg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unit restarts every 15-30 s: the refusal is in the journal every time, the phone hears
    about it once an hour, and a dead tg never turns the refusal into something else."""
    monkeypatch.setattr(watch_sinks, "stderr_is_journal", lambda *a, **k: True)
    tg = Tg()
    with pytest.raises(UsageError):
        refuse_dry_run_service("u1", runner=tg)
    (call,) = tg.calls
    assert call[0].endswith("tg") and call[1:3] == ["--tag", "problem"]
    assert "[u1]" in call[-1]
    assert "--dry-run" in call[-1] and "NOT being delivered" in call[-1]
    for _ in range(3):  # the restarts of the next hour
        with pytest.raises(UsageError):
            refuse_dry_run_service("u1", runner=tg)
    assert len(tg.calls) == 1
    assert (
        watch_sinks.notify_held_service("u1", runner=tg, now=time.time() + 3601) is True
    )
    assert len(tg.calls) == 2
    broken = Tg(fail=9)
    assert (
        watch_sinks.notify_held_service("u1", runner=broken, now=time.time() + 9000)
        is False
    )
    with pytest.raises(UsageError):
        refuse_dry_run_service("u1", runner=Tg(fail=9))


def test_a_test_never_messages_the_user_about_a_held_service(
    xdg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise AssertionError("tg must not run from a test")

    monkeypatch.setattr(subprocess, "run", boom)
    assert watch_sinks.notify_held_service("u1") is False


# ---- the automatic pause is the LAST step -----------------------------------------------------


class Pauser:
    """auto_pause.AutoPauser stand-in: logs into `order`, pauses (or not) for any event."""

    def __init__(self, order: list[str], outcome: str = "paused") -> None:
        self.order, self.outcome, self.calls = order, outcome, 0

    def pause(self, events: list[Event]) -> auto_pause.PauseResult | None:
        self.calls += 1
        self.order.append("pause")
        return auto_pause.PauseResult(
            "u1",
            self.outcome,
            "pretend",
            "00006D",
            "a.gcode",
            events[0],
            None,
            "http://192.168.0.26",
        )


class OrderedTg(Tg):
    def __init__(self, order: list[str]) -> None:
        super().__init__()
        self.order = order

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.order.append("tg")
        return super().__call__(cmd, **kw)


def test_the_pause_only_happens_after_every_channel_failed_and_before_the_tg_message(
    xdg: Path,
) -> None:
    order: list[str] = []
    pauser = Pauser(order)
    # 1. a live subscriber takes it: no pause, no tg
    subscribe()
    c = Chain(Broker(), tg=OrderedTg(order), pauser=pauser)
    c.process(noodle(sev=CRITICAL))
    assert pauser.calls == 0 and order == []
    # 2. the subscriber is dead but the agent starts: still no pause, no tg
    Registry().remove(lambda s: True)
    subscribe("deadbeef")
    c = Chain(Broker(), tg=OrderedTg(order), pauser=pauser)
    c.process(noodle(sev=CRITICAL))
    assert pauser.calls == 0 and order == []
    # 3. nobody can judge: pause FIRST, then the message that says so
    c = Chain(Broker(repair="recorded"), tg=OrderedTg(order), pauser=pauser)
    c.process(noodle(sev=CRITICAL))
    assert order == ["pause", "tg"] and pauser.calls == 1
    text = c.tg.calls[0][-1]
    assert (
        "PAUSED the print (a.gcode)" in text
        and "Resume:" in text
        and "http://192.168.0.26" in text
    )
    assert c.counters()["auto_pause_paused"] == 1


def test_a_crashing_pauser_never_stops_the_words_from_reaching_the_user(
    xdg: Path,
) -> None:
    class Boom:
        def pause(self, events: list[Event]) -> None:
            raise OSError("moonraker exploded")

    c = Chain(Broker(repair="recorded"), pauser=Boom())
    c.process(noodle(sev=CRITICAL))
    (call,) = c.tg.calls
    assert "automatic pause crashed" in call[-1] and "NOT paused" in call[-1]
    assert (
        c.counters()["auto_pause_failed"] == 1 and c.counters()["fallback_tg_sent"] == 1
    )


def test_no_pause_for_a_batch_without_a_qualifying_event_but_the_message_still_goes(
    xdg: Path,
) -> None:
    class Quiet:
        def pause(self, events: list[Event]) -> None:
            return None

    c = Chain(Broker(repair="recorded"), pauser=Quiet())
    c.process(noodle(sev=WARNING))
    (call,) = c.tg.calls
    assert "PAUSED" not in call[-1] and call[-1].startswith("u1: possible spaghetti")


def test_the_dispatcher_records_the_pause_as_an_event_and_wires_the_policy(
    xdg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base: dict[str, Any] = {
        "sinks": {"stdout": False, "exec": [], "steer": [], "tg_fallback": True},
        "min_severity": "info",
        "dedup_s": 0.0,
        "agent_ack_s": 33.0,
        "message_cooldown_s": 120.0,
    }
    on, off = Dispatcher(), Dispatcher()
    on.add_settings("u1", {**base, "pause_policy": "critical-only"})
    off.add_settings("u1", {**base, "pause_policy": "off"})
    tg_on, tg_off = on.routes["tg"].sink, off.routes["tg"].sink
    assert isinstance(tg_on, TgSink) and isinstance(tg_off, TgSink)
    assert (
        isinstance(tg_on.pausers.get("u1"), auto_pause.AutoPauser)
        and "u1" not in tg_off.pausers
    )
    assert (
        tg_on.ledger is not None
        and tg_on.on_pause is not None
        and tg_on.cooldowns == {"u1": 120.0}
    )
    agent = on.routes["printer-agent"].sink
    assert (
        isinstance(agent, PrinterAgentSink)
        and agent.agents is not None
        and agent.agents.broker is on.broker
    )
    # no tg route (tg_fallback false) -> no pauser can exist
    quiet = Dispatcher()
    quiet.add_settings(
        "u1",
        {
            **base,
            "sinks": {**base["sinks"], "tg_fallback": False},
            "pause_policy": "critical-only",
        },
    )
    assert "tg" not in quiet.routes
    # the recorded event lands in events.jsonl for the next agent and on stderr for the journal
    result = auto_pause.PauseResult(
        "u1", "paused", "pretend", "00006D", "a.gcode", noodle(sev=CRITICAL), None
    )
    assert tg_on.on_pause is not None
    tg_on.on_pause(result)
    line = json.loads((agent_dir("u1") / "events.jsonl").read_text().splitlines()[-1])
    assert line["kind"] == "auto_pause" and line["data"]["outcome"] == "paused"


def test_settings_refuse_a_pause_nobody_would_be_told_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from printer_ops import devices

    monkeypatch.setattr(
        auto_pause, "resolve_policy", lambda device, configured, **kw: "critical-only"
    )
    dev = devices.Device(
        "u1", "moonraker", "h", 7125, None, tmp_path, watch={"tg_fallback": False}
    )
    assert (
        watch_run.settings_for(dev, {})["pause_policy"] == "off"
    )  # the default never pauses silently
    explicit = devices.Device(
        "u1",
        "moonraker",
        "h",
        7125,
        None,
        tmp_path,
        watch={"tg_fallback": False, "pause_without_agent": "critical-only"},
    )
    with pytest.raises(Exception, match="a pause nobody is told about"):
        watch_run.settings_for(explicit, {})
    on = devices.Device(
        "u1", "moonraker", "h", 7125, None, tmp_path, watch={"agent_ack_seconds": 45}
    )
    s = watch_run.settings_for(on, {})
    assert (
        s["pause_policy"] == "critical-only"
        and s["agent_ack_s"] == 45.0
        and s["sinks"]["tg_fallback"] is True
    )
    with pytest.raises(Exception, match="agent_ack_seconds"):
        watch_run.settings_for(
            devices.Device(
                "u1",
                "moonraker",
                "h",
                7125,
                None,
                tmp_path,
                watch={"agent_ack_seconds": 1},
            ),
            {},
        )


def test_the_tg_route_is_the_only_fallback_stage_sink() -> None:
    assert TgSink(runner=Tg()).stage == FALLBACK and TgSink(runner=Tg()).agent is False


# ---- one short message per incident ------------------------------------------------------------


def incident(frame: str | None = None) -> list[Event]:
    """The three events of the 2026-10-22 U1 incident, as one Dispatcher batch."""
    data: dict[str, Any] = {"frame": frame} if frame else {}
    return [
        Event(
            "u1",
            "exception",
            CRITICAL,
            "u1: printer error 2 (detected noodle) (layer 41, 63%)",
            data,
            key="e",
        ),
        Event(
            "u1",
            "gcode_error",
            CRITICAL,
            "u1: G-code error: !! MCU 'mcu' shutdown: Timer too close\n"
            + "mcu dump " * 300,
            {"line": "!! raw dump"},
            key="g",
        ),
        Event(
            "u1",
            "state",
            WARNING,
            "u1: printing -> paused (layer 41, 63%)",
            {"to": "paused"},
            key="s",
        ),
    ]


def test_the_three_events_of_one_incident_become_one_short_message(xdg: Path) -> None:
    order: list[str] = []
    frame = frame_file(xdg)
    c = Chain(Broker(repair="recorded"), tg=OrderedTg(order), pauser=Pauser(order))
    c.process(*incident(frame))
    (call,) = c.tg.calls
    assert call[1:5] == ["--tag", "problem", "--photo", frame]
    lines = call[-1].splitlines()
    assert 1 < len(lines) <= 5 and len(set(lines)) == len(lines)
    assert lines[0] == "u1: printer error 2 (detected noodle) (layer 41, 63%)"
    assert lines[1] == "+2 related: gcode_error, state"
    assert (
        lines[2].startswith("Watcher PAUSED the print (a.gcode).")
        and "http://192.168.0.26" in lines[2]
    )
    assert (
        "mcu dump" not in call[-1]
        and "!!" not in call[-1]
        and "paused (layer" not in call[-1]
    )


def test_a_failed_pause_is_one_line_and_the_headline_is_cut_to_the_first_200_chars(
    xdg: Path,
) -> None:
    long_first = Event(
        "u1", "exception", CRITICAL, "u1: " + "x" * 400 + "\nsecond line", {}, key="l"
    )
    c = Chain(Broker(repair="recorded"), pauser=Pauser([], outcome="failed"))
    c.process(long_first)
    lines = c.tg.calls[0][-1].splitlines()
    assert len(lines) == 2 and len(lines[0]) == 200 and lines[0].endswith("…")
    assert lines[1] == "Watcher could NOT pause the print — check the printer."


# ---- outgoing limiter ---------------------------------------------------------------------------

KINDS = ("vision_spaghetti", "gcode_error", "heater_drift")


def ev(kind: str, sev: str = WARNING, i: int = 0) -> Event:
    return Event("u1", kind, sev, f"u1: {kind} #{i}", {}, key=f"{kind}:{i}")


class Limited:
    """A TgSink with its limiter state, a fake clock and a recording `tg`."""

    def __init__(self, tg: Tg | None = None, cooldown_s: float = 600.0) -> None:
        self.now = [1000.0]
        self.tg = tg or Tg()
        self.state = DeliveryState()
        self.sink = TgSink(runner=self.tg, clock=lambda: self.now[0])
        self.sink.ledger = self.state
        self.sink.attach("u1", cooldown_s=cooldown_s)

    def texts(self) -> list[str]:
        return [call[-1] for call in self.tg.calls]


def test_ten_mixed_events_over_a_minute_are_one_message_then_one_summary_after_the_cooldown(
    xdg: Path,
) -> None:
    lim = Limited()
    for i in range(10):
        lim.now[0] = 1000.0 + 6 * i
        lim.sink.deliver([ev(KINDS[i % 3], i=i)])
    assert lim.texts() == ["u1: vision_spaghetti #0"]
    assert lim.state.read()["counters"]["u1"]["fallback_tg_folded"] == 9
    lim.now[0] = 1000.0 + 599
    lim.sink.maintain()
    assert len(lim.tg.calls) == 1  # the cooldown is not over
    lim.now[0] = 1000.0 + 601
    lim.sink.maintain()
    assert lim.texts()[1:] == [
        "u1: +9 more: gcode_error, heater_drift, vision_spaghetti"
    ]
    lim.sink.maintain()
    lim.now[0] += 3600
    lim.sink.maintain()
    assert len(lim.tg.calls) == 2  # said once, never again


def test_an_escalation_passes_once_and_the_rest_waits_for_the_summary(
    xdg: Path,
) -> None:
    lim = Limited()
    lim.sink.deliver([ev("vision_spaghetti")])
    for i in range(1, 6):
        lim.now[0] += 5
        lim.sink.deliver([ev("gcode_error", i=i)])
    assert len(lim.tg.calls) == 1
    lim.now[0] += 5
    lim.sink.deliver([ev("exception", CRITICAL)])
    assert len(lim.tg.calls) == 2 and lim.texts()[1] == "u1: exception #0"
    for i in range(
        3
    ):  # critical again: same severity as the last message now, so folded
        lim.now[0] += 5
        lim.sink.deliver([ev("exception", CRITICAL, i=i + 1)])
    assert len(lim.tg.calls) == 2
    lim.now[0] += 601
    lim.sink.maintain()
    assert lim.texts()[2:] == ["u1: +8 more: gcode_error, exception"]


def test_the_next_message_after_the_cooldown_carries_the_folded_line_and_starts_a_fresh_incident(
    xdg: Path,
) -> None:
    lim = Limited()
    lim.sink.deliver([ev("vision_spaghetti")])
    lim.now[0] += 60
    lim.sink.deliver([ev("gcode_error", i=1)])
    lim.sink.deliver([ev("heater_drift", i=2)])
    lim.now[0] += 700  # a second incident, no maintain() ran in between
    lim.sink.deliver([ev("vision_spaghetti", i=3)])
    assert lim.texts()[1:] == [
        "u1: vision_spaghetti #3\n+2 more: gcode_error, heater_drift"
    ]
    lim.sink.maintain()
    assert len(lim.tg.calls) == 2
    lim.now[0] += 30  # and its own cooldown is running
    lim.sink.deliver([ev("vision_spaghetti", i=4)])
    assert len(lim.tg.calls) == 2


def test_after_a_flushed_summary_the_next_alert_is_a_fresh_message_immediately(
    xdg: Path,
) -> None:
    lim = Limited()
    lim.sink.deliver([ev("vision_spaghetti")])
    lim.now[0] += 10
    lim.sink.deliver([ev("gcode_error", i=1)])
    lim.now[0] += 700
    lim.sink.maintain()
    lim.sink.deliver([ev("vision_spaghetti", i=2)])
    assert lim.texts() == [
        "u1: vision_spaghetti #0",
        "u1: +1 more: gcode_error",
        "u1: vision_spaghetti #2",
    ]


def test_the_limiter_is_shared_between_watcher_processes(xdg: Path) -> None:
    watch, vision = (
        Limited(),
        Limited(),
    )  # two processes: own sinks and clocks, one state file
    watch.sink.deliver([ev("vision_spaghetti")])
    vision.now[0] += 20
    vision.sink.deliver([ev("vision_spaghetti", i=1)])
    assert len(watch.tg.calls) == 1 and vision.tg.calls == []


def test_a_failed_send_hands_its_slot_back(xdg: Path) -> None:
    lim = Limited(Tg(fail=2))  # the tagged call and the plain retry both fail
    with pytest.raises(RuntimeError, match="plain retry"):
        lim.sink.deliver([ev("vision_spaghetti")])
    lim.now[0] += 5
    lim.sink.deliver([ev("vision_spaghetti", i=1)])
    assert lim.texts()[-1] == "u1: vision_spaghetti #1" and len(lim.tg.calls) == 3


def test_the_pause_is_never_limited_only_the_message_is(xdg: Path) -> None:
    order: list[str] = []
    pauser = Pauser(order)
    c = Chain(Broker(repair="recorded"), pauser=pauser)
    c.process(noodle(sev=CRITICAL))
    c.now[0] += 30
    c.process(
        noodle(frame_file(xdg), sev=CRITICAL)
    )  # same severity inside the cooldown
    assert pauser.calls == 2 and len(c.tg.calls) == 1
    assert (
        c.counters()["auto_pause_paused"] == 2
        and c.counters()["fallback_tg_folded"] == 1
    )


def test_the_cooldown_setting_is_validated_and_defaults_to_ten_minutes(
    tmp_path: Path,
) -> None:
    from printer_ops import devices

    def cooldown(watch: dict[str, Any]) -> float:
        dev = devices.Device("u1", "moonraker", "h", 7125, None, tmp_path, watch=watch)
        return float(watch_run.settings_for(dev, {})["message_cooldown_s"])

    assert cooldown({}) == 600.0 and cooldown({"message_cooldown_minutes": 3}) == 180.0
    with pytest.raises(Exception, match="message_cooldown_minutes"):
        cooldown({"message_cooldown_minutes": -1})


def test_the_agents_role_and_the_subscriber_footer_ask_for_one_message_per_incident(
    xdg: Path,
) -> None:
    role = printer_agent.ROLE.format(printer="u1", events="e", fresh="f")
    assert (
        "AT MOST ONE tg message" in role and "10 minutes" in role and "5 lines" in role
    )
    text = subscriptions.alert_text([noodle()], "[x]", [])
    assert "ONE short Russian message per incident" in text and "10 minutes" in text
