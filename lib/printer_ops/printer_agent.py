"""printer_agent.py — the temporary omp agent of one printer, for alerts no subscriber took.

WHAT: `PrinterAgentSink` (LAST_RESORT stage of the watch Dispatcher) gets the warning+ events
  that no live agent (a `--steer` target or a `3d printer subscribe` session) took. Per printer
  it keeps ONE interactive omp session running in tmux:
      [systemd-run --user --scope] tmux -L SOCKET new-session -d -s 3d-printer-agent-NAME \
          -c <state>/printer-agents/NAME \
          -- omp --append-system-prompt <dir>/role.md "<first alert>" @<frame>...
  The first alert is its opening message; later alerts reach it through `tg-ctl omp-live send`
  (it is found by its cwd, the per-printer dir). It judges each alert (frame, events log,
  `3d printer status`) and decides itself whether to message the user (`tg`). It lives until a
  live session subscribes to every kind of that printer at warning or lower: it is then asked to run
  `3d printer agent handoff NAME --summary ...`, which forwards the summary to the subscriber
  and kills the tmux session.
  SOCKET is `3d-printer-agent` for the real user's default state dir; any other state dir (a
  test HOME, a custom XDG_STATE_HOME) gets its own `3d-printer-agent-<hash>` server, and under
  pytest the real tmux is refused outright (spawn_refusal), so a test never touches or shadows
  the production agents (#399).

WHY: a false U1 "noodle" alarm once went straight to the user, and no target session is
  guessed: without an explicit live subscriber, a dedicated agent judges first. Only when this
  agent cannot take the alert (start failed 3 times, not up after one silent restart, restarted
  too recently) the Dispatcher's FALLBACK sink tells the user itself (`tg`, optional pause).

FILES (<state>/printer-agents/NAME/): role.md (the standing instructions), events.jsonl (every
  event routed to the agent), pane.log (the tmux pane). Start/handoff/error state lives in
  subscriptions.DeliveryState (`agents`).

LIMITS: one start per printer per START_EVERY_S (shared by all watcher processes); a FAILED start
  (tmux/omp missing, tmux error, agent not up in time) is retried sooner with backoff
  (BACKOFF_BASE_S, doubling, capped at START_EVERY_S) and counted (`agent_start_failed`,
  `agent_not_acked`, `agent_restart_limit`: DeliveryState counters, shown by `agent list`).
  Waiting for a starting agent to show up in omp-live (READY_TIMEOUT_S, the acknowledgement
  window; `watch.agent_ack_seconds`) happens on a per-printer thread,
  never on the dispatcher thread: a slow U1 agent must not delay a K1 alert. If it does not
  show up, the tmux session is killed and a NEW agent is started silently once (the user is
  told nothing about an agent that is merely restarting); only when that one is not up either do
  the events go back to the Dispatcher's FALLBACK sinks (the emergency tg) through
  `Sink.on_unreached`. A synchronous start that fails is retried in place (START_RETRY_DELAYS_S).

STATE (`DeliveryState.agents[PRINTER]`): started / stopped, last_ts + last_kinds (the last alert an agent
  took), last_error + last_error_ts + consecutive_errors (failed starts / deliveries since the last
  success), start_claimed (restart limit), and `dry_run_ts` + `dry_run_events` (alerts a `--dry-run`
  watcher "delivered" to this agent without sending anything; cleared by the next real delivery).
  A watcher that runs with `--dry-run` used to leave NO trace here: its journal said
  `[3d printer alert -> temporary u1 agent]` while no agent started, nothing was written to
  events.jsonl and the tg fallback was held back, because the sink reports a dry-run alert as reached
  (2026-10-22: the PAUSED alert of 20:22:59 went nowhere). `3d printer agent list` and
  `3d printers doctor --check alert-fallback-agent` now say so. Refs #526.

INVARIANTS: stdlib only; never raises into the watch loop (the sink records and logs); this
  module itself never talks to a printer.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from errors import ThreeDError, UsageError
from printer_ops.agentsub import SubscriptionsUnavailable
from printer_ops.subscriptions import (
    DeliveryState,
    Registry,
    alert_text,
    counter_lines,
    fresh_frame_hint,
    frames_of,
    iso,
    names,
    parse,
)
from printer_ops.watch import WARNING, Event, severity_rank
from printer_ops.watch_sinks import LAST_RESORT, OmpLive, Runner, Sink, find_tool

SESSION_PREFIX = "3d-printer-agent-"
# Own tmux server: the user's tmux sessions never share it (nor its cgroup), and a watcher
# restart cannot take them down. Its name comes from tmux_socket(): the production state dir
# keeps this plain name, any other state dir (a test HOME) gets its own server.
TMUX_SOCKET = "3d-printer-agent"
# A test that really wants the tmux/omp spawn path (with fake binaries on PATH) sets this to 1;
# anything else under pytest is refused: a test-started omp agent once ran ~21 h on the
# production socket under the production session name (#399).
ALLOW_UNDER_TEST_ENV = "THREED_TEST_REAL_PRINTER_AGENT"
_REAL_RUN = subprocess.run  # captured at import, so a later monkeypatch of subprocess.run is not mistaken for a fake
AGENT_MIN_SEVERITY = WARNING
START_EVERY_S = 600.0
BACKOFF_BASE_S = 30.0   # first retry window after a failed start: 30 s, 60 s, 120 s, ... up to START_EVERY_S
READY_TIMEOUT_S = 90.0
START_RETRY_DELAYS_S = (2.0, 5.0)   # a failed synchronous start is retried twice before the alert is handed on
_PASS_ENV = ("PATH", "HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")


def _log(msg: str) -> None:
    print(f"printer-agent: {msg}", file=sys.stderr, flush=True)


def agents_root() -> Path:
    from cli.paths import state_dir

    return state_dir() / "printer-agents"


def agent_dir(printer: str) -> Path:
    return agents_root() / printer


def session_name(printer: str) -> str:
    # tmux rewrites `.` and `:` in session names, so `-t =NAME` would never match them
    return SESSION_PREFIX + printer.replace(".", "_").replace(":", "_")


def _default_agents_root() -> Path | None:
    """`printer-agents` under the real user's default state dir (the passwd home, not $HOME)."""
    try:
        import pwd

        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):  # no passwd entry for this uid (some containers): no default install
        return None
    return home / ".local" / "state" / "3d-cli" / "printer-agents"


def tmux_socket() -> str:
    """The agents' tmux server (`tmux -L NAME`). The real user's default state dir keeps the plain
    TMUX_SOCKET; any other state dir (a test HOME, a custom XDG_STATE_HOME) gets a server named
    after it, so its sessions never collide with the production agents' same-named ones."""
    root = agents_root().resolve()
    default = _default_agents_root()
    if default is not None and root == default.resolve():
        return TMUX_SOCKET
    return f"{TMUX_SOCKET}-{hashlib.sha256(str(root).encode()).hexdigest()[:10]}"


def _under_pytest() -> str | None:
    """How this process shows it runs under pytest, or None."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return "PYTEST_CURRENT_TEST is set"
    for what, path in (("HOME", Path.home()), ("the state dir", agents_root())):
        if any(part.startswith("pytest-of-") for part in path.parts):
            return f"{what} {path} is a pytest tmp dir"
    return None


def spawn_refusal() -> str | None:
    """Why the real tmux (and so a real omp agent) must not run here: under pytest, unless the
    test set ALLOW_UNDER_TEST_ENV=1 — and even then never on the production tmux server. None
    outside tests."""
    why = _under_pytest()
    if why is None:
        return None
    if os.environ.get(ALLOW_UNDER_TEST_ENV) != "1":
        return why
    if tmux_socket() == TMUX_SOCKET:
        return f"{ALLOW_UNDER_TEST_ENV}=1, but the state dir is the production one ({agents_root()})"
    return None


ROLE = """You are the TEMPORARY alert agent for the 3D printer `{printer}`.
No omp session is subscribed to this printer's alerts right now, so you judge them before the
user hears anything. The camera/firmware detectors are noisy: most alerts are false alarms.

For every alert message you get (the first one is below, later ones arrive while you idle):
1. Look at the evidence: open every frame path with your read tool; check
   `3d printer status {printer}`; the full event history is in {events}.
   No frame or too old: {fresh}.
2. Decide: REAL print failure (spaghetti/noodle, detached or knocked-over part, blob on the
   nozzle, layer shift, printing in air, filament runout, heater fault) or FALSE ALARM?
3. Real: tell the user via `tg` — one short Russian message (at most 5 lines) with the frame:
   `tg --photo FRAME "{printer}: <что видно>, <что советуешь>"`. Send AT MOST ONE tg message
   per incident: alerts of the same or lower severity within 10 minutes of your message get no
   new message (note them for yourself); only an escalation or a material change gets one short
   follow-up. False alarm: do not message the user; one line for yourself is enough.
4. Never pause, cancel, or send G-code or any command to the printer without the user's
   explicit ok. ONE exception (policy D5), for serious faults: the wrong material loaded, a
   wrong or dangerous temperature, carbon-fibre (CF) filament on a brass nozzle. Then pause the
   print with `3d printer pause {printer} --yes` if `3d printer --help` lists that command
   (otherwise do not touch the printer), and call the user at once:
   `tg call me --say "<коротко по-русски, что случилось>"`.
5. Do not edit files and do not start other work. Stay idle between alerts.

Handover: when you are told that a session has subscribed to {printer}, run exactly once:
  3d printer agent handoff {printer} --summary '<alerts seen, your verdicts, what you told the user>'
It forwards your summary to that session and ends this temporary session.
"""


def attach_hint(printer: str) -> str:
    return f"tmux -L {tmux_socket()} attach -t {session_name(printer)}"


def config_note(cwd: Path) -> str:
    """The agent runs in its state dir; a project-local printer-devices.yaml of the watcher
    (which overrides the global one by name) must still apply to its `3d printer` commands."""
    local = cwd / "printer-devices.yaml"
    if not local.is_file():
        return ""
    return (f"\nPrinter config: the watcher uses {local}, which overrides the global one. Run every "
            f"`3d printer ...` command from that directory: `cd {shlex.quote(str(cwd))} && 3d printer ...`.\n")


def agent_alert(events: list[Event], printer: str) -> str:
    return alert_text(events, f"[3d printer alert -> temporary {printer} agent]",
                      [f"Event history: {agent_dir(printer) / 'events.jsonl'}. You stay running for the next alert."])


def _pass_env() -> list[str]:
    """`-e K=V` pairs for the environment the agent's omp inherits (PATH, HOME, the XDG dirs)."""
    return [x for k in _PASS_ENV if os.environ.get(k) for x in ("-e", f"{k}={os.environ[k]}")]


def _frame_args(events: list[Event]) -> list[str]:
    """`@FRAME` arguments: every frame of `events` that exists, once."""
    return [f"@{f}" for f in dict.fromkeys(f for e in events for f in frames_of(e)) if Path(f).is_file()]


class SpawnRefused(RuntimeError):
    """The real tmux/omp must not run here (a test): raised before anything is spawned or recorded."""


class AgentUnavailable(RuntimeError):
    """The printer's agent cannot take the alert now; `counter` is the chain counter it bumps."""

    def __init__(self, message: str, counter: str) -> None:
        super().__init__(message)
        self.counter = counter


def record_event(e: Event) -> None:
    """An event the watcher itself produced about this printer (`auto_pause`): appended to the agent's
    events.jsonl (what a later agent reads) and printed as one JSON line for the journal."""
    line = json.dumps(e.to_json(), ensure_ascii=False, default=str)
    print(line, file=sys.stderr, flush=True)
    try:
        d = agent_dir(e.printer)
        d.mkdir(parents=True, exist_ok=True)
        with (d / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        _log(f"{e.printer}: cannot append to events.jsonl: {exc}")


class _Pending:
    """Alerts awaiting a starting agent. Settled exactly once: delivered (or the agent took
    them as its opening prompt), or handed to `on_unreached`."""

    def __init__(self, events: list[Event], on_unreached: Callable[[list[Event]], None] | None) -> None:
        self.events = events
        self.on_unreached = on_unreached
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._settled = False

    def settle(self) -> bool:
        """-> True for the first caller (it owns the events)."""
        with self._lock:
            first, self._settled = not self._settled, True
            return first

    def give_up(self) -> None:
        if self.settle() and self.on_unreached is not None:
            self.on_unreached(self.events)


class PrinterAgents:
    """Start, find, message and stop the per-printer temporary agents."""

    def __init__(self, *, runner: Runner = subprocess.run, live: OmpLive | None = None,
                 state: DeliveryState | None = None, tmux: str | None = None, omp: str | None = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 ready_timeout_s: float = READY_TIMEOUT_S, start_every_s: float = START_EVERY_S,
                 scope: bool = True) -> None:
        self.runner = runner
        self.live = live or OmpLive(runner=runner)
        self.state = state or DeliveryState()
        self.tmux_bin = tmux
        self.omp_bin = omp
        self.clock = clock
        self.sleep = sleep
        self.ready_timeout_s = ready_timeout_s
        self.start_every_s = start_every_s
        self.waiting: list[_Pending] = []
        self.scope = scope   # start the tmux server in its own systemd scope, outside the watcher unit

    def _refuse_under_test(self) -> None:
        """Raise before any real tmux/omp/omp-live call under pytest: an injected runner is a fake,
        the default one spawns real processes on the user's machine."""
        if self.runner is _REAL_RUN and (why := spawn_refusal()):
            raise SpawnRefused(f"refusing to run the real tmux/omp for the temporary printer agent under a test ({why}); "
                               f"fake the runner, or set {ALLOW_UNDER_TEST_ENV}=1 with fake tmux/omp on PATH")

    # ---- tmux -----------------------------------------------------------------------------
    def _tmux(self, *args: str, scoped: bool = False) -> subprocess.CompletedProcess[str]:
        self._refuse_under_test()
        tmux = self.tmux_bin or find_tool("tmux")
        if not tmux:
            raise RuntimeError("tmux not found: the temporary printer agent runs in a tmux session")
        prefix: list[str] = []
        systemd_run = find_tool("systemd-run") if scoped and self.scope else None
        if systemd_run:  # else a first server would live in (and die with) the watcher unit's cgroup
            prefix = [systemd_run, "--user", "--scope", "--quiet", "--collect"]
        return self.runner([*prefix, tmux, "-L", tmux_socket(), *args], text=True, capture_output=True, timeout=20)

    def running(self, printer: str) -> bool:
        try:
            return self._tmux("has-session", "-t", f"={session_name(printer)}").returncode == 0
        except (RuntimeError, OSError, subprocess.SubprocessError):
            return False

    def known(self, printers: tuple[str, ...] = ()) -> list[str]:
        """Printers (all, or these) whose temporary agent is running."""
        root = agents_root()
        if not printers and root.is_dir():
            printers = tuple(sorted(p.name for p in root.iterdir() if p.is_dir()))
        return [p for p in printers if self.running(p)]

    # ---- omp-live -------------------------------------------------------------------------
    def host(self, printer: str, hosts: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        """The live omp session running in the printer's agent dir."""
        want = str(agent_dir(printer).resolve())
        for h in self.live.sessions() if hosts is None else hosts:
            cwd = str(h.get("cwd") or "")
            if cwd and str(Path(cwd).resolve()) == want:
                return h
        return None

    def _wait_ready(self, printer: str) -> dict[str, Any]:
        """The agent's omp-live host once it is up. A transient omp-live failure is retried
        until the deadline; the tmux session may appear late (another watcher is creating it).
        On giving up the session is stopped, so the agent never also gets the alert later."""
        deadline = self.clock() + self.ready_timeout_s
        seen_running = False
        while True:
            try:
                h = self.host(printer)
            except Exception as exc:  # tg-ctl hiccup: retry within the deadline
                _log(f"{printer}: omp-live status failed while the agent starts: {exc}")
                h = None
            if h is not None:
                return h
            if self.running(printer):
                seen_running = True
            elif seen_running:
                raise RuntimeError(f"temporary {printer} agent exited while starting (see "
                                   f"{agent_dir(printer) / 'pane.log'})")
            if self.clock() >= deadline:
                self.stop(printer, release=False)   # a failed start keeps its restart-limit slot
                raise RuntimeError(f"temporary {printer} agent did not come up within {self.ready_timeout_s:g} s "
                                   f"(see {agent_dir(printer) / 'pane.log'}); stopped it")
            self.sleep(2.0)

    # ---- start limits ---------------------------------------------------------------------
    def start_window_s(self, printer: str) -> float:
        """Minimum seconds between two start attempts: START_EVERY_S after a good start (a crash loop
        guard), a growing backoff after failed ones so a fixed tmux/omp is retried soon."""
        failures = self.state.agent(printer).get("start_failures")
        if isinstance(failures, int) and not isinstance(failures, bool) and failures > 0:
            return min(BACKOFF_BASE_S * 2 ** min(failures - 1, 16), self.start_every_s)   # capped exponent: a corrupt count stays cheap
        return self.start_every_s

    def _start_failed(self, printer: str, why: str, counter: str) -> None:
        """A start that did not give an agent: counted, so the next attempt waits longer."""
        def change(data: dict[str, Any]) -> None:
            row = data["agents"].setdefault(printer, {})
            n = row.get("start_failures")
            row["start_failures"] = (n if isinstance(n, int) and not isinstance(n, bool) else 0) + 1
            c = data["counters"].setdefault(printer, {})
            c[counter] = int(c.get(counter, 0)) + 1

        self.state.update(change)
        _log(f"{printer}: ALERT NOT DELIVERED TO AN AGENT ({counter}): {why}")

    def record_error(self, printer: str, why: str) -> None:
        """A failed start / delivery: the last error and how many failed in a row (reset by the next
        alert an agent took), so `agent list` and the doctor can tell one hiccup from a dead fallback."""
        now = iso(self.clock())

        def change(data: dict[str, Any]) -> None:
            row = data["agents"].setdefault(printer, {})
            n = row.get("consecutive_errors")
            row.update(last_error=why, last_error_ts=now,
                       consecutive_errors=(n if isinstance(n, int) and not isinstance(n, bool) else 0) + 1)

        self.state.update(change)

    def record_success(self, printer: str, events: list[Event]) -> None:
        """The agent took `events`: remember it, and clear the error streak and any dry-run marker."""
        self.state.set_agent(printer, last_ts=iso(self.clock()), last_kinds=sorted({e.kind for e in events}),
                             consecutive_errors=0, dry_run_ts=None, dry_run_events=None)

    def record_dry_run(self, printer: str, events: list[Event]) -> None:
        """A `--dry-run` watcher pretended to deliver `events`: nothing was sent and no agent was
        started, so say so where `agent list` and the doctor look."""
        now = iso(self.clock())

        def change(data: dict[str, Any]) -> None:
            row = data["agents"].setdefault(printer, {})
            n = row.get("dry_run_events")
            row.update(dry_run_ts=now, dry_run_events=(n if isinstance(n, int) and not isinstance(n, bool) else 0) + len(events))

        self.state.update(change)

    # ---- lifecycle ------------------------------------------------------------------------
    def start(self, printer: str, events: list[Event]) -> None:
        omp = self.omp_bin or find_tool("omp")
        if not omp:
            raise RuntimeError("omp not found: cannot start the temporary printer agent")
        d = agent_dir(printer)
        d.mkdir(parents=True, exist_ok=True)
        role = d / "role.md"
        role.write_text(ROLE.format(printer=printer, events=d / "events.jsonl", fresh=fresh_frame_hint(printer))
                        + config_note(Path.cwd()), encoding="utf-8")
        r = self._tmux("new-session", "-d", "-s", session_name(printer), "-c", str(d), "-x", "200", "-y", "50",
                       *_pass_env(), "--", omp, "--append-system-prompt", str(role), agent_alert(events, printer),
                       *_frame_args(events), scoped=True)
        if r.returncode != 0:
            raise RuntimeError(f"tmux new-session failed: {(r.stderr or r.stdout or '').strip()[:300]}")
        self._tmux("pipe-pane", "-t", f"={session_name(printer)}", "-o",
                   f"cat >> {shlex.quote(str(d / 'pane.log'))}")
        self.state.set_agent(printer, started=iso(self.clock()), handoff_asked=None, stopped=None)
        _log(f"started the temporary {printer} agent ({attach_hint(printer)})")

    def stop(self, printer: str, *, release: bool = True) -> bool:
        """Kill the agent's tmux session. `release` frees the restart-limit slot: the limit guards
        against crash-looping starts, not against a new agent after a deliberate stop/handoff."""
        self._refuse_under_test()   # before any state change: a refused stop must leave the slot claimed
        if release:  # before the kill: `agent handoff` runs inside the session it kills
            self.state.set_agent(printer, start_claimed=None)
        stopped = self._tmux("kill-session", "-t", f"={session_name(printer)}").returncode == 0
        if stopped:
            self.state.set_agent(printer, stopped=iso(self.clock()))
        return stopped

    def deliver(self, printer: str, events: list[Event],
                on_unreached: Callable[[list[Event]], None] | None = None) -> str:
        """Hand `events` to the printer's agent, starting it if needed. -> what happened.
        A live agent gets them now; a starting one is awaited on a background thread, which
        calls `on_unreached(events)` if it never shows up. Raises RuntimeError when no agent
        can take them at all (restart limit, tmux/omp missing, a test without fakes)."""
        self._refuse_under_test()
        d = agent_dir(printer)
        d.mkdir(parents=True, exist_ok=True)
        with (d / "events.jsonl").open("a", encoding="utf-8") as fh:
            for e in events:
                fh.write(json.dumps(e.to_json(), ensure_ascii=False, default=str) + "\n")
        h = self.host(printer)
        if h is not None:
            self.live.send(h, agent_alert(events, printer))
            return f"sent to the running {printer} agent (pid {h.get('pid')})"
        if self.running(printer):  # just started (by this or another watcher): send once it is up
            self._await(printer, events, on_unreached, send=True)
            return f"the {printer} agent is starting; the alert follows once it is up"
        now = self.clock()
        window = self.start_window_s(printer)
        if not self.state.claim_start(printer, now, window):
            claimed = self.state.agent(printer).get("start_claimed")
            if isinstance(claimed, (int, float)) and 0 <= now - claimed < self.ready_timeout_s:
                # another watcher (e.g. vision while watch reports the same noodle) is starting it
                self._await(printer, events, on_unreached, send=True)
                return f"another watcher is starting the {printer} agent; the alert follows once it is up"
            self.state.bump(printer, "agent_restart_limit")
            raise AgentUnavailable(f"temporary {printer} agent was started less than {window / 60:g} min ago "
                                   "and is not running (restart limit)", "agent_restart_limit")
        for attempt in range(len(START_RETRY_DELAYS_S) + 1):   # silent: the user hears nothing unless all fail
            try:
                self.start(printer, events)
                break
            except Exception as exc:
                self._start_failed(printer, str(exc), "agent_start_failed")
                if attempt == len(START_RETRY_DELAYS_S):
                    raise AgentUnavailable(str(exc), "agent_start_failed") from exc
                self.sleep(START_RETRY_DELAYS_S[attempt])
        self._await(printer, events, on_unreached, send=False)
        return f"starting the {printer} agent ({attach_hint(printer)})"

    def _await(self, printer: str, events: list[Event], on_unreached: Callable[[list[Event]], None] | None,
               *, send: bool) -> None:
        w = _Pending(events, on_unreached)

        def wait() -> None:
            try:
                restarted = False
                try:
                    h = self._wait_ready(printer)
                except Exception as first:   # not up: one silent restart before anyone is told
                    _log(f"{printer}: {first}; starting a new agent silently")
                    self._start_failed(printer, str(first), "agent_not_acked")
                    self.stop(printer, release=False)   # the half-started session, if it is still there
                    self.start(printer, events)
                    restarted = True   # the new agent got the events as its opening prompt
                    h = self._wait_ready(printer)
                if send and not restarted and w.settle():
                    self.live.send(h, agent_alert(events, printer))
                self.state.set_agent(printer, start_failures=0)
                _log(f"{printer}: the agent is up (pid {h.get('pid')})")
            except Exception as exc:  # never raised: the events go to the fallback instead
                _log(f"{printer}: {exc}")
                self._start_failed(printer, str(exc), "agent_not_acked")
                self.record_error(printer, str(exc))
                w.give_up()
            w.settle()

        # a daemon: `join` (Dispatcher.close) hands what is still pending at its deadline to the
        # fallback, so shutdown stays within its budget and nothing is silently dropped
        w.thread = threading.Thread(target=wait, name=f"printer-agent-{printer}", daemon=True)
        self.waiting = [p for p in self.waiting if p.thread is not None and p.thread.is_alive()]
        self.waiting.append(w)
        w.thread.start()

    def join(self, timeout: float | None = None) -> None:
        """Wait for the background readiness checks (tests, shutdown); `timeout` is the total."""
        deadline = None if timeout is None else time.monotonic() + timeout
        for w in list(self.waiting):
            if w.thread is not None:
                w.thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
            w.give_up()   # still starting at the deadline: the fallback gets the alert now

    def request_handoff(self, printer: str, subscriber: dict[str, Any],
                        hosts: list[dict[str, Any]] | None = None) -> bool:
        """Ask the running agent (once per agent session) to hand over to `subscriber`."""
        if not agent_dir(printer).is_dir():
            return False
        h = self.host(printer, hosts)
        asked = f"{h.get('sessionId')}->{subscriber.get('sessionId')}" if h is not None else ""
        before = self.state.agent(printer).get("handoff_asked")
        before = before if isinstance(before, list) else []
        if h is None or asked in before:
            return False  # asked once per (agent, subscriber): a new subscriber asks again
        self.live.send(h, (
            f"[3d printer agent] Session {subscriber.get('sessionId')} (pid {subscriber.get('pid')}, "
            f"{subscriber.get('title')!r}) has subscribed to {printer} alerts and takes over now. Run exactly once:\n"
            f"3d printer agent handoff {printer} --summary '<alerts seen, your verdicts, what you told the user>'"))
        self.state.set_agent(printer, handoff_asked=[*before, asked], handoff_asked_ts=iso(self.clock()))
        return True


class PrinterAgentSink(Sink):
    """LAST_RESORT stage: warning+ events no live agent took go to the printer's temporary agent."""

    name = "printer-agent"
    rate = None
    agent = True
    stage = LAST_RESORT

    def __init__(self, *, agents: PrinterAgents | None = None, dry_run: bool = False) -> None:
        super().__init__()
        self.agents = agents
        self.dry_run = dry_run

    def close(self, timeout: float) -> None:
        if self.agents is not None:
            self.agents.join(timeout)

    def agents_for(self, printer: str) -> PrinterAgents | None:
        """The agents of this sink, built on first use; None when the shared library is unavailable."""
        if self.agents is None:
            try:
                self.agents = PrinterAgents()
            except SubscriptionsUnavailable as exc:   # no library, no agent: the tg fallback gets them
                self.stats.last_error = f"{printer}: {exc.message}"
                _log(f"{printer}: {exc.message}")
        return self.agents

    def deliver(self, events: list[Event], suppressed: int = 0) -> list[Event]:
        mine = [e for e in events if severity_rank(e.severity) >= severity_rank(AGENT_MIN_SEVERITY)]
        by_printer: dict[str, list[Event]] = {}
        for e in mine:
            by_printer.setdefault(e.printer, []).append(e)
        reached: list[Event] = []
        for printer, evs in by_printer.items():
            agents = self.agents_for(printer)
            if agents is None:
                continue
            if self.dry_run:
                _log(f"dry-run temporary {printer} agent ({session_name(printer)}):\n{agent_alert(evs, printer)}")
                agents.record_dry_run(printer, evs)  # the only persisted trace: nothing else happens
                reached += evs
                continue
            try:
                what = agents.deliver(printer, evs, self.on_unreached)
            except Exception as exc:  # never into the watch loop: the tg fallback gets them
                self.stats.last_error = f"{printer}: {exc}"
                _log(f"{printer}: {exc}")
                agents.record_error(printer, str(exc))
                if not isinstance(exc, AgentUnavailable):   # those were counted where they happened
                    agents.state.bump(printer, "agent_start_failed")
                continue
            _log(f"{printer}: {what}")
            agents.record_success(printer, evs)
            reached += evs
        return reached


def agent_sink(state: DeliveryState, ready_timeout_s: float, *, dry_run: bool = False) -> PrinterAgentSink:
    """The LAST_RESORT sink of a watcher. Without the agent-tools library no agent can start: the sink then
    reports each batch as not taken (`PrinterAgentSink.agents_for`) and the `tg` fallback gets it."""
    try:
        return PrinterAgentSink(agents=PrinterAgents(state=state, ready_timeout_s=ready_timeout_s), dry_run=dry_run)
    except SubscriptionsUnavailable:
        return PrinterAgentSink(dry_run=dry_run)


# ---- CLI ------------------------------------------------------------------------------------

USAGE = """3d printer agent list [--json]
3d printer agent stop PRINTER
3d printer agent handoff PRINTER --summary TEXT

  The temporary omp agent of a printer: warning+ alerts that no live subscribed session took
  (`3d printer subscribe --help`) go to it. It runs in tmux session 3d-printer-agent-PRINTER on
  its own tmux server (watch it: `tmux -L 3d-printer-agent attach -t 3d-printer-agent-u1`),
  cwd ~/.local/state/3d-cli/printer-agents/
  PRINTER/ (role.md, events.jsonl, pane.log). A state dir other than the default one (a custom
  XDG_STATE_HOME, a test HOME) gets its own server 3d-printer-agent-<hash>: `list` prints the
  attach command. Started on the first such alert with
      tmux -L 3d-printer-agent new-session -d -s 3d-printer-agent-PRINTER -c DIR -- omp --append-system-prompt
          DIR/role.md "<alert>" @FRAME
  at most once per 10 min per printer after a good start (a failed start is retried with backoff
  30 s, 60 s, ... capped at 10 min); it decides itself whether to message the user (tg). The start
  is acknowledged when the agent shows up in `tg-ctl omp-live` within 90 s (`watch.agent_ack_seconds`).
  When the agent cannot start or does not come up, nobody is left to judge the alert: the
  watcher sends one short message to the user itself via `tg` with the frame (`watch.tg_fallback`,
  default on; at most one per incident, `watch.message_cooldown_minutes`), and for a few high-confidence
  critical findings pauses the print first (`3d printer vision --help`). A start that fails, or an agent
  that is not up within the window, is retried silently first: the user hears nothing about a restart.
  When a live session subscribes to every kind of the printer (at warning or lower), the
  agent is asked to hand over and runs `handoff`.

  list      running agents: tmux session, live omp pid, started, last alert/error, handoff, and the
            failure counters of the whole delivery chain per printer (agent_start_failed,
            agent_not_acked, agent_restart_limit, subscriber_dead, fallback_tg_sent, ...);
            a DRY-RUN line when a `--dry-run` run swallowed alerts instead of delivering them
            (`3d printers doctor PRINTER --check alert-fallback-agent` explains whether the fallback works)
  stop      kill the printer's agent session
  handoff   (run by the agent) forward --summary to every live session subscribed to every
            kind of the printer (warning+), then stop the agent; exit 1 (agent kept) when no subscriber is live

Examples:
  3d printer agent list
  3d printer agent list --json | jq '.[] | {printer, live}'
  3d printer agent stop u1
  3d printer agent handoff u1 --summary 'two noodle alerts, both false (purge line); user not told'"""


def _agent_rows(agents: PrinterAgents, printers: list[str], hosts: list[dict[str, Any]] | None,
                full: dict[str, Any]) -> list[dict[str, Any]]:
    state = full["agents"]
    rows = []
    for p in printers:
        h = agents.host(p, hosts) if hosts is not None else None
        rows.append({"printer": p, "session": session_name(p), "running": agents.running(p),
                     "live": None if hosts is None else h is not None, "pid": h.get("pid") if h else None,
                     "dir": str(agent_dir(p)), "attach": attach_hint(p), "state": state.get(p, {}),
                     "counters": full["counters"].get(p, {})})
    return rows


def _print_agent(r: dict[str, Any]) -> None:
    st = r["state"]
    live = {True: f"live pid {r['pid']}", False: "not in omp-live", None: "omp-live unknown"}[r["live"]]
    print(f"{r['printer']}  {r['session']}: {'running' if r['running'] else 'stopped'}, {live}")
    print(f"  started {st.get('started') or '-'}; last alert {st.get('last_ts') or '-'} "
          f"{','.join(st.get('last_kinds') or [])}; handoff asked {st.get('handoff_asked_ts') or '-'}")
    if st.get("last_error"):
        streak = st.get("consecutive_errors")
        print(f"  last error: {st.get('last_error_ts')} {st['last_error']}"
              + (f" ({streak} in a row)" if isinstance(streak, int) and streak > 1 else ""))
    if st.get("dry_run_ts"):
        print(f"  DRY-RUN: {st.get('dry_run_events', '?')} alert(s) were swallowed by a `--dry-run` watcher, the last at "
              f"{st['dry_run_ts']}: it prints them and starts no agent. Fix the unit: "
              f"3d printers doctor {r['printer']} --check watch-units-dry-run")
    print(f"  dir: {r['dir']}")
    print(f"  attach: {r['attach']}")


def cmd_list(argv: list[str]) -> int:
    _, opts = parse(argv, {"--json"}, "agent list")
    agents = PrinterAgents()
    root = agents_root()
    printers = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    try:
        hosts: list[dict[str, Any]] | None = agents.live.sessions()
    except Exception:
        hosts = None
    full = agents.state.read()
    rows = _agent_rows(agents, printers, hosts, full)
    if opts.get("--json"):
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0
    if not rows:
        print("no temporary printer agents")
    for line in counter_lines(full["counters"]):
        print(f"delivery failures {line}")
    for r in rows:
        _print_agent(r)
    return 0


def cmd_stop(argv: list[str]) -> int:
    pos, _ = parse(argv, set(), "agent stop")
    if len(pos) != 1:
        raise UsageError("`printer agent stop` takes one PRINTER", command="printer",
                         remediation=["3d printer agent stop u1"])
    printer = names(pos[0], "PRINTER")[0]
    try:
        stopped = PrinterAgents().stop(printer)
    except SpawnRefused as exc:
        raise ThreeDError(str(exc), command="printer") from exc
    print(f"stopped {session_name(printer)}" if stopped else f"no {session_name(printer)} running")
    return 0


def cmd_handoff(argv: list[str]) -> int:
    pos, opts = parse(argv, {"--summary"}, "agent handoff")
    if len(pos) != 1 or not str(opts.get("--summary") or "").strip():
        raise UsageError("`printer agent handoff` takes one PRINTER and --summary TEXT", command="printer",
                         remediation=["3d printer agent handoff u1 --summary 'one false noodle alarm; user not told'"])
    printer = names(pos[0], "PRINTER")[0]
    agents = PrinterAgents()
    try:
        agents._refuse_under_test()   # first: nothing is sent or recorded for a stop that cannot happen
    except SpawnRefused as exc:
        raise ThreeDError(str(exc), command="printer") from exc
    try:
        hosts = agents.live.sessions()
    except RuntimeError as exc:
        print(f"cannot reach the omp sessions ({exc}): the temporary agent stays", file=sys.stderr)
        return 1
    targets: dict[str, dict[str, Any]] = {}
    for s in Registry().load():
        if s.takes_over(printer):
            try:
                h = OmpLive.resolve(s.session, hosts, titles=False)[0]
            except RuntimeError:
                continue
            targets.setdefault(str(h.get("sessionId")), h)
    if not targets:
        print(f"no live session is subscribed to {printer}: the temporary agent stays", file=sys.stderr)
        return 1
    text = (f"[3d printer agent handoff] {printer}: the temporary agent hands its alerts over to you. Its summary:\n"
            f"{opts['--summary'].strip()}\nEvent history: {agent_dir(printer) / 'events.jsonl'}")
    for h in targets.values():
        agents.live.send(h, text)
        print(f"handed over {printer} to session {h.get('sessionId')} (pid {h.get('pid')})")
    agents.state.set_agent(printer, handed_over=iso(agents.clock()), stopped=iso(agents.clock()))
    agents.stop(printer)  # last: this command usually runs inside that very tmux session
    return 0


def run(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE)
        return 0 if argv else 1
    sub, rest = argv[0], argv[1:]
    if sub == "list":
        return cmd_list(rest)
    if sub == "stop":
        return cmd_stop(rest)
    if sub == "handoff":
        return cmd_handoff(rest)
    raise UsageError(f"unknown `printer agent` subcommand {sub!r}", command="printer",
                     remediation=["Use list, stop or handoff — see `3d printer agent --help`."])


__all__ = ["ALLOW_UNDER_TEST_ENV", "USAGE", "AgentUnavailable", "PrinterAgentSink", "PrinterAgents", "agent_alert",
           "agent_dir", "record_event", "run", "session_name", "spawn_refusal", "tmux_socket"]
