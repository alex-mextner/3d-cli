"""Golden replay of the printer alert delivery chain (Refs #703).

One fixed, recorded sequence of events goes through the REAL Dispatcher / SubscriptionSink /
PrinterAgentSink / TgSink / DeliveryState / Registry with a fake runner (tg-ctl, tmux, omp, tg), a fake
clock and tmp HOME/XDG dirs. What is compared byte for byte with `tests/golden/printer_alerts/`:

  transcript.txt                every runner argv (tmux with its systemd scope, tg-ctl omp-live status/send
                                with the delivered message text, tg), the sorted log lines of each step and
                                the agent dir files (role.md, events.jsonl)
  subscriptions.yaml            the registry file as it ends
  printer-subscriptions.json    the delivery state as it ends

The golden files were generated from the code BEFORE the shared-library migration and must not change
with it: the migration keeps printer behaviour byte-identical. Regenerate only for an intended behaviour
change: `UPDATE_PRINTER_ALERT_GOLDEN=1 pytest tests/test_printer_alert_golden.py`.

Normalised (they differ per machine/run, not per behaviour): the tmp root, the per-state-dir tmux socket
hash, the request ids of `omp-live send`, the wall-clock stamp of the handover request. The threaded readiness check of the printer agent runs inline
(its start order against the main thread would otherwise reorder state keys between runs); everything it
does is still the real code.
"""

from __future__ import annotations

import difflib
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from printer_ops.printer_agent import PrinterAgents, PrinterAgentSink, agent_dir
from printer_ops.subscriptions import DeliveryState, Registry, Subscription, SubscriptionSink, make
from printer_ops.watch import CRITICAL, INFO, WARNING, Event
from printer_ops.watch_sinks import Dispatcher, TgSink
from test_printer_subscribe import MAIN, Fake

GOLDEN = Path(__file__).parent / "golden" / "printer_alerts"
UPDATE_ENV = "UPDATE_PRINTER_ALERT_GOLDEN"
CREATED = "2026-01-01T00:00:00+00:00"
START = 1_000_000.0
DAY = 86400.0
LIVE = "01a12cd6"  # MAIN's session
DEAD = "deadbeef"  # nobody runs it
SECOND = "01a11af0"  # OTHER's session


class InlineThread:
    """`threading.Thread` that runs its target inside `start()`: deterministic ordering of the
    agent's readiness check against the dispatcher thread."""

    def __init__(self, target: Callable[..., Any] | None = None, name: str | None = None, args: tuple[Any, ...] = (),
                 daemon: bool | None = None) -> None:
        self._target, self._args = target, args

    def start(self) -> None:
        if self._target is not None:
            self._target(*self._args)

    def join(self, timeout: float | None = None) -> None:
        return None

    def is_alive(self) -> bool:
        return False


class GoldenFake(Fake):
    """The shared tg-ctl/tmux fake plus a switch for an unreachable `omp-live status`."""

    def __init__(self) -> None:
        super().__init__()
        self.status_down = False

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if self.status_down and cmd[:3] == ["tg-ctl", "omp-live", "status"]:
            self.raw.append(cmd)
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "tg-ctl: bridge down")
        return super().__call__(cmd, **kw)


class Tg:
    """The `tg` CLI: records every call; `fail` = the next N calls exit 1."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.fail = 0

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if self.fail > 0:
            self.fail -= 1
            return subprocess.CompletedProcess(cmd, 1, "", "tg: refused")
        return subprocess.CompletedProcess(cmd, 0, "OK tg#1", "")


class Replay:
    """u1 routed like `Dispatcher.add_settings` routes it, driven step by step; `out` is the transcript."""

    def __init__(self, root: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.root, self.capsys = root, capsys
        self.t = [START]
        self.run, self.tg = GoldenFake(), Tg()
        self.out: list[str] = []
        self.seen_raw = self.seen_tg = 0
        self.frame = root / "u1-spaghetti.jpg"
        self.frame.write_bytes(b"\xff\xd8 not a real jpeg")
        self.state = DeliveryState()
        self.agents = PrinterAgents(
            runner=self.run, tmux="tmux", omp="omp", clock=self.now, sleep=self.sleep, ready_timeout_s=10.0,
            state=self.state)
        self.subs = SubscriptionSink(
            runner=self.run, state=self.state, clock=self.now, bed_check=self.bed_check, settle_s=0.0,
            sleep=self.sleep, threaded=False)
        self.tg_sink = TgSink(runner=self.tg, clock=self.now)
        self.tg_sink.ledger = self.state
        self.d = Dispatcher(dedup_s=600.0, clock=self.now)
        self.d.add("u1", [self.subs, PrinterAgentSink(agents=self.agents), self.tg_sink], INFO, 600.0)
        self.tg_sink.attach("u1")

    def now(self) -> float:
        return self.t[0]

    def sleep(self, seconds: float) -> None:
        self.t[0] += seconds

    def bed_check(self, printer: str) -> dict[str, Any]:
        return {"bed": "clear", "plate": "present", "z": 120.0, "source": "camera", "frame": str(self.frame),
                "reason": "nothing stands on the plate", "view": {}}

    def event(self, kind: str, severity: str, text: str, data: dict[str, Any] | None = None, key: str = "") -> Event:
        return Event("u1", kind, severity, text, data or {}, key=key or f"u1:{kind}:{severity}:{text}", ts=self.t[0])

    def noodle(self, kind: str = "vision_spaghetti", **data: Any) -> Event:
        return self.event(kind, WARNING, "u1: possible spaghetti on camera (score 0.83)",
                          {"p": 0.832, "frame": str(self.frame), **data})

    def subscribe(self, session: str, **kw: Any) -> Subscription:
        return Registry().put(make(session=session, printers=["u1"], created=CREATED, **kw))[0]

    def unsubscribe(self, session: str) -> None:
        Registry().remove(lambda s: s.session == session)

    def advance(self, seconds: float) -> None:
        self.t[0] += seconds

    def step(self, label: str, *events: Event, maintain: bool = False) -> None:
        self.out += [f"== {label} (t+{self.t[0] - START:g}s)"]
        for e in events:
            self.out.append(f"event {e.kind} {e.severity} key={e.key}")
        if maintain:
            self.out.append("maintain")
            self.d.maintain()
        if events:
            taken = self.d.process(list(events))
            self.out.append(f"taken by an agent: {[e.kind for e in taken]}")
        self.out += self.new_calls()
        self.out += [f"log| {line}" for line in sorted(self.capsys.readouterr().err.splitlines())]
        self.out.append(f"t+{self.t[0] - START:g}s at the end")

    def new_calls(self) -> list[str]:
        lines = [f"RUN {block(argv)}" for argv in self.run.raw[self.seen_raw:]]
        lines += [f"TG {block(argv)}" for argv in self.tg.calls[self.seen_tg:]]
        self.seen_raw, self.seen_tg = len(self.run.raw), len(self.tg.calls)
        return lines

    def agent_files(self) -> list[str]:
        out = ["== agent dir u1"]
        for name in ("role.md", "events.jsonl"):
            path = agent_dir("u1") / name
            out += [f"-- {name}", path.read_text(encoding="utf-8") if path.is_file() else "(missing)"]
        return out


def block(argv: list[str]) -> str:
    """One call, one argument per line: a message text keeps its own line breaks."""
    return "\n".join(f"  [{i}] " + arg.replace("\n", "\n        ") for i, arg in enumerate(argv))


def scenario(r: Replay) -> None:
    registry = Registry().path
    registry.parent.mkdir(parents=True)
    registry.write_text("prune_after_days: 3\nsubscriptions: []\n", encoding="utf-8")   # an extra top-level key survives every save
    sub = r.subscribe(LIVE)
    r.out.append(f"subscribed {sub.id}")
    r.step("live subscriber gets a spaghetti warning with its frame", r.noodle())
    r.advance(5)
    r.step("critical exception goes to the same subscriber",
           r.event("exception", CRITICAL, "u1: the watcher hit an exception (RuntimeError: boom)",
                   {"error": "RuntimeError: boom"}))
    r.advance(5)
    r.step("an info state event is below the subscriber's minimum", r.event(
        "state", INFO, "u1: printing -> paused", {"from": "printing", "to": "paused"}))
    r.advance(5)
    r.step("the same alert again inside the dedup window is dropped", r.noodle())

    armed = r.subscribe(LIVE, once=True, on="bed-free")
    r.out.append(f"armed bed-free {armed.id}")
    r.advance(60)
    r.step("the job ended: the one-shot bed-free subscription fires and is removed", r.event(
        "state", INFO, "u1: printing -> complete", {"from": "printing", "to": "complete"}))

    r.unsubscribe(LIVE)
    r.subscribe(DEAD)
    r.advance(60)
    r.step("a dead subscriber is never sent to: no live one, so the temporary agent starts", r.noodle("vision_blob"))
    r.advance(30)
    r.step("the running agent gets the next alert by omp-live send", r.noodle("printer_noodle_verdict"))

    r.subscribe(LIVE)
    r.advance(30)
    r.step("a live subscriber that takes every kind is sent to and the agent is asked to hand over",
           r.noodle("vision_layer_shift"))
    r.advance(30)
    r.step("the handover is asked once per agent and subscriber", r.noodle("vision_detached"))

    r.unsubscribe(LIVE)
    r.out.append(f"agent stopped: {r.agents.stop('u1')}")
    r.run.tmux_ok = False
    r.advance(700)
    r.step("no subscriber and tmux broken: three failed starts, then tg with the frame",
           r.event("exception", CRITICAL, "u1: heater fault", {"frame": str(r.frame)}, key="u1:fault:1"))
    r.advance(10)
    r.step("inside the restart window and the tg cooldown: refused start, folded message",
           r.event("exception", CRITICAL, "u1: heater fault again", {}, key="u1:fault:2"))
    r.tg.fail = 2
    r.advance(700)
    r.step("tg refuses twice: the failure is counted and the limiter slot handed back",
           r.noodle("vision_spaghetti_late"))
    r.advance(700)
    r.step("the cooldown ended: the folded alerts go out as one +N more line", maintain=True)
    r.run.tmux_ok = True
    r.advance(700)
    r.step("tmux works again: the agent starts and the backoff resets", r.noodle("vision_recovered"))

    r.unsubscribe(DEAD)
    r.subscribe(SECOND)
    r.run.status_down = True
    r.advance(700)
    r.step("tg-ctl cannot tell who is live: unreachable, nothing sent", r.noodle("vision_unreachable"))
    r.run.status_down = False
    r.run.receipt = False
    r.advance(30)
    r.step("a send without the host's receipt is not a delivery", r.noodle("vision_unacked"))
    r.run.receipt = True
    r.unsubscribe(SECOND)

    r.subscribe(DEAD)
    r.advance(60)
    r.step("a subscriber found dead", r.noodle("vision_dead_again"))
    r.advance(4 * DAY)
    r.step("dead for more than prune_after_days: removed from the registry and remembered", maintain=True)
    r.subscribe(LIVE, kinds=["vision_*", "exception"], note="golden")   # the registry ends with every entry shape
    r.subscribe(SECOND, once=True, on="bed-free")
    r.out += r.agent_files()


def normalise(text: str, root: Path) -> str:
    for name in {str(root), str(root.resolve())}:
        text = text.replace(name, "$TMP")
    text = re.sub(r"3d-printer-agent-[0-9a-f]{10}", "3d-printer-agent-<hash>", text)
    text = re.sub(r"3d-printer-watch-\d+-\d+-[0-9a-f]{8}", "3d-printer-watch-<rid>", text)
    # the handover request is stamped by a PrinterAgents the SubscriptionSink builds with the wall clock
    return re.sub(r'("handoff_asked_ts": )"[^"]+"', r'\1"<wall clock>"', text)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scope = bin_dir / "systemd-run"
    scope.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    scope.chmod(0o755)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for var, sub in (("XDG_CONFIG_HOME", "config"), ("XDG_STATE_HOME", "state"), ("XDG_CACHE_HOME", "cache"),
                     ("XDG_DATA_HOME", "data")):
        monkeypatch.setenv(var, str(tmp_path / sub))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(threading, "Thread", InlineThread)
    yield tmp_path
    monkeypatch.undo()
    time.tzset()


def check(name: str, got: str) -> None:
    path = GOLDEN / name
    if os.environ.get(UPDATE_ENV) == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(got, encoding="utf-8")
        return
    want = path.read_text(encoding="utf-8")
    if got != want:
        diff = "\n".join(difflib.unified_diff(want.splitlines(), got.splitlines(), f"golden/{name}", "now", lineterm="",
                                              n=2))
        pytest.fail(f"{name} differs from the golden file (printer behaviour changed):\n{diff[:6000]}")


def test_alert_delivery_replay_matches_the_golden_files(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    r = Replay(env, capsys)
    scenario(r)
    registry = Registry().path.read_text(encoding="utf-8")
    state = DeliveryState().path.read_text(encoding="utf-8")
    check("transcript.txt", normalise("\n".join(r.out) + "\n", env))
    check("subscriptions.yaml", normalise(registry, env))
    check("printer-subscriptions.json", normalise(state, env))


def test_the_scenario_exercises_every_branch_it_claims(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The golden files are only worth comparing when the replay really went through each path."""
    r = Replay(env, capsys)
    scenario(r)
    text = "\n".join(r.out)
    raw = r.run.raw
    sends = [a for a in raw if a[:3] == ["tg-ctl", "omp-live", "send"]]
    assert any(a[3] == str(MAIN["pid"]) for a in sends), "a subscriber was never sent to"
    assert any(a[3].startswith("9") for a in sends), "the temporary agent was never sent to"
    assert any("new-session" in a for a in raw) and any("kill-session" in a for a in raw)
    assert any(a[0].endswith("systemd-run") and "--scope" in a for a in raw), "the agent was not started in a scope"
    assert len(r.tg.calls) >= 4
    st = r.state.read()
    for name in ("subscriber_dead", "subscriber_send_failed", "subscriber_unreachable", "agent_start_failed",
                 "agent_restart_limit", "fallback_tg_sent", "fallback_tg_failed", "fallback_tg_folded"):
        assert st["counters"]["u1"].get(name), f"{name} never counted: {st['counters']}"
    assert st["pruned"]
    assert "has subscribed to u1 alerts and takes over now" in text
    assert "the job ended, the bed is free" in text
    assert "more:" in text, "the folded alerts were never flushed"
