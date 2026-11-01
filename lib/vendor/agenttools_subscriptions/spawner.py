"""Start, find and stop an agent's interactive omp session in tmux.

Generalised from 3d-cli's ``PrinterAgents`` (tmux server of its own, ``systemd-run --user --scope``
so a producer restart cannot take the agent down, role file, ready-wait by cwd through ``omp-live``,
silent retries, restart-limit slot + backoff, refusal to run for real under a test). A *slot* is the
thing the agent watches (a printer, a topic); naming and directories are injected so a consumer keeps
its own session names, tmux sockets and state dirs.

The subscriber has to be an INTERACTIVE omp session: ``omp -p`` (what ``rig-detached-omp`` starts)
exits after one turn and never hosts ``omp-live``, so it could never receive a later event.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .omp_live import OmpLive, Runner
from .state import DeliveryState, iso

REAL_RUN = subprocess.run  # captured at import, so a later monkeypatch of subprocess.run is not mistaken for a fake
ALLOW_UNDER_TEST_ENV = "AGENT_SUB_ALLOW_SPAWN_UNDER_TEST"
START_EVERY_S = 600.0
BACKOFF_BASE_S = 30.0   # first retry window after a failed start: 30 s, 60 s, 120 s, ... up to START_EVERY_S
READY_TIMEOUT_S = 90.0
START_RETRY_DELAYS_S = (2.0, 5.0)   # a failed synchronous start is retried twice before it is given up
PASS_ENV = ("PATH", "HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")
TOOL_DIRS = ("~/.local/bin", "/home/linuxbrew/.linuxbrew/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")


def _find_tool(name: str) -> Optional[str]:
    """PATH first, then the usual install dirs (a systemd user unit has a minimal PATH)."""
    found = shutil.which(name)
    if found:
        return found
    for d in TOOL_DIRS:
        p = Path(d).expanduser() / name
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


find_tool = _find_tool   # public alias for consumers that build their own lookup on top


def under_pytest(extra_paths: Sequence[Path] = ()) -> Optional[str]:
    """How this process shows it runs under pytest, or None."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return "PYTEST_CURRENT_TEST is set"
    for what, path in (("HOME", Path.home()), *(("the state dir", p) for p in extra_paths)):
        if any(part.startswith("pytest-of-") for part in path.parts):
            return f"{what} {path} is a pytest tmp dir"
    return None


class SpawnRefused(RuntimeError):
    """The real tmux/omp must not run here (a test): raised before anything is spawned or recorded."""


class AgentUnavailable(RuntimeError):
    """The slot's agent cannot take the event now; ``counter`` is the chain counter it bumps."""

    def __init__(self, message: str, counter: str) -> None:
        super().__init__(message)
        self.counter = counter


class AgentSpawner:
    """Start, find, wait for and stop the interactive omp agent of each slot."""

    def __init__(self, *, state: DeliveryState, tmux_socket: Callable[[], str],
                 session_name: Callable[[str], str], slot_dir: Callable[[str], Path],
                 refusal: Callable[[], Optional[str]] = lambda: None,
                 runner: Runner = subprocess.run, live: Optional[OmpLive] = None,
                 tmux: Optional[str] = None, omp: Optional[str] = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 ready_timeout_s: float = READY_TIMEOUT_S, start_every_s: float = START_EVERY_S,
                 scope: bool = True, log: Callable[[str], None] = lambda msg: None,
                 noun: str = "agent", allow_env: str = ALLOW_UNDER_TEST_ENV,
                 slot_label: Callable[[str], str] = lambda slot: f"agent {slot}",
                 retry_delays_s: Sequence[float] = START_RETRY_DELAYS_S,
                 find_tool: Optional[Callable[[str], Optional[str]]] = None) -> None:
        self.state = state
        self._socket, self._session, self._dir = tmux_socket, session_name, slot_dir
        self._refusal = refusal
        self.runner = runner
        self.live = live or OmpLive(runner=runner)
        self.tmux_bin, self.omp_bin = tmux, omp
        self.clock, self.sleep = clock, sleep
        self.ready_timeout_s, self.start_every_s = ready_timeout_s, start_every_s
        self.scope = scope   # start the tmux server in its own systemd scope, outside the producer's unit
        self.log = log
        self.noun, self.allow_env = noun, allow_env   # the wording consumers' messages and tests pin
        self.slot_label = slot_label
        self.retry_delays_s = tuple(retry_delays_s)
        self.find_tool = find_tool or _find_tool   # a consumer's tests pin which binaries may be found

    # ---- tmux ---------------------------------------------------------------------------------
    def refuse_under_test(self) -> None:
        """Raise before any real tmux/omp/omp-live call under a test: an injected runner is a fake, the
        default one spawns real processes on the user's machine."""
        if self.runner is REAL_RUN:
            why = self._refusal()
            if why:
                raise SpawnRefused(f"refusing to run the real tmux/omp for the {self.noun} under a test ({why}); "
                                   f"fake the runner, or set {self.allow_env}=1 with fake tmux/omp on PATH")

    def tmux(self, *args: str, scoped: bool = False) -> "subprocess.CompletedProcess[str]":
        self.refuse_under_test()
        tmux = self.tmux_bin or self.find_tool("tmux")
        if not tmux:
            raise RuntimeError(f"tmux not found: the {self.noun} runs in a tmux session")
        prefix: List[str] = []
        systemd_run = self.find_tool("systemd-run") if scoped and self.scope else None
        if systemd_run:  # else a first server would live in (and die with) the producer unit's cgroup
            prefix = [systemd_run, "--user", "--scope", "--quiet", "--collect"]
        return self.runner([*prefix, tmux, "-L", self._socket(), *args], text=True, capture_output=True, timeout=20)

    def running(self, slot: str) -> bool:
        try:
            return self.tmux("has-session", "-t", f"={self._session(slot)}").returncode == 0
        except (RuntimeError, OSError, subprocess.SubprocessError):
            return False

    # ---- omp-live -----------------------------------------------------------------------------
    def host(self, slot: str, hosts: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
        """The live omp session running in the slot's agent dir."""
        want = str(self._dir(slot).resolve())
        for h in self.live.sessions() if hosts is None else hosts:
            cwd = str(h.get("cwd") or "")
            if cwd and str(Path(cwd).resolve()) == want:
                return h
        return None

    def wait_ready(self, slot: str) -> Dict[str, Any]:
        """The agent's omp-live host once it is up. A transient omp-live failure is retried until the
        deadline; the tmux session may appear late. On giving up the session is stopped."""
        deadline = self.clock() + self.ready_timeout_s
        seen_running = False
        while True:
            try:
                h = self.host(slot)
            except Exception as exc:  # tg-ctl hiccup: retry within the deadline
                self.log(f"{slot}: omp-live status failed while the agent starts: {exc}")
                h = None
            if h is not None:
                return h
            if self.running(slot):
                seen_running = True
            elif seen_running:
                raise RuntimeError(f"{self.slot_label(slot)} exited while starting (see {self._dir(slot) / 'pane.log'})")
            if self.clock() >= deadline:
                self.stop(slot, release=False)   # a failed start keeps its restart-limit slot
                raise RuntimeError(f"{self.slot_label(slot)} did not come up within {self.ready_timeout_s:g} s "
                                   f"(see {self._dir(slot) / 'pane.log'}); stopped it")
            self.sleep(2.0)

    # ---- start limits -------------------------------------------------------------------------
    def start_window_s(self, slot: str) -> float:
        """Minimum seconds between two start attempts: ``start_every_s`` after a good start (a crash-loop
        guard), a growing backoff after failed ones so a fixed tmux/omp is retried soon."""
        failures = self.state.agent(slot).get("start_failures")
        if isinstance(failures, int) and not isinstance(failures, bool) and failures > 0:
            return min(BACKOFF_BASE_S * 2 ** min(failures - 1, 16), self.start_every_s)   # capped exponent: a corrupt count stays cheap
        return self.start_every_s

    def start_failed(self, slot: str, why: str, counter: str) -> None:
        """A start that did not give an agent: counted, so the next attempt waits longer."""
        def change(data: Dict[str, Any]) -> None:
            row = data["agents"].setdefault(slot, {})
            n = row.get("start_failures")
            row["start_failures"] = (n if isinstance(n, int) and not isinstance(n, bool) else 0) + 1
            c = data["counters"].setdefault(slot, {})
            c[counter] = int(c.get(counter, 0)) + 1

        self.state.update(change)
        self.log(f"{slot}: ALERT NOT DELIVERED TO AN AGENT ({counter}): {why}")

    def record_error(self, slot: str, why: str) -> None:
        """A failed start / delivery: the last error and how many failed in a row."""
        now = iso(self.clock())

        def change(data: Dict[str, Any]) -> None:
            row = data["agents"].setdefault(slot, {})
            n = row.get("consecutive_errors")
            row.update(last_error=why, last_error_ts=now,
                       consecutive_errors=(n if isinstance(n, int) and not isinstance(n, bool) else 0) + 1)

        self.state.update(change)

    def record_success(self, slot: str, kinds: Sequence[str]) -> None:
        """The agent took events: remember it, and clear the error streak and any dry-run marker."""
        self.state.set_agent(slot, last_ts=iso(self.clock()), last_kinds=sorted(set(kinds)),
                             consecutive_errors=0, dry_run_ts=None, dry_run_events=None)

    # ---- lifecycle ----------------------------------------------------------------------------
    def on_started(self, slot: str) -> None:
        """Hook: the tmux session of ``slot`` was created (consumers log their own wording)."""
        self.log(f"started the {slot} agent")

    def new_session_args(self, slot: str, omp: str, role: Path, prompt: str, frames: Sequence[str],
                         extra_env: Optional[Dict[str, str]]) -> List[str]:
        """The ``tmux new-session`` arguments (pure: also what a dry run prints)."""
        env = [x for k in PASS_ENV if os.environ.get(k) for x in ("-e", f"{k}={os.environ[k]}")]
        for k, v in (extra_env or {}).items():
            env += ["-e", f"{k}={v}"]
        return ["new-session", "-d", "-s", self._session(slot), "-c", str(self._dir(slot)), "-x", "200", "-y", "50",
                *env, "--", omp, "--append-system-prompt", str(role), prompt, *[f"@{f}" for f in frames]]

    def describe_start(self, slot: str, *, prompt: str, frames: Sequence[str] = (),
                       extra_env: Optional[Dict[str, str]] = None, **_ignored: Any) -> str:
        """The exact command a start would run, without running anything (``--dry-run``)."""
        args = self.new_session_args(slot, self.omp_bin or "omp", self._dir(slot) / "role.md", prompt, frames, extra_env)
        return shlex.join(["tmux", "-L", self._socket(), *args])

    def start(self, slot: str, *, role_text: str, prompt: str, frames: Sequence[str] = (),
              extra_env: Optional[Dict[str, str]] = None) -> None:
        """Write the role file and start omp in a detached tmux session in the slot's dir; the prompt is
        the agent's opening message (so a started agent needs no second send)."""
        omp = self.omp_bin or self.find_tool("omp")
        if not omp:
            raise RuntimeError(f"omp not found: cannot start the {self.noun}")
        d = self._dir(slot)
        d.mkdir(parents=True, exist_ok=True)
        role = d / "role.md"
        role.write_text(role_text, encoding="utf-8")
        r = self.tmux(*self.new_session_args(slot, omp, role, prompt, frames, extra_env), scoped=True)
        if r.returncode != 0:
            raise RuntimeError(f"tmux new-session failed: {(r.stderr or r.stdout or '').strip()[:300]}")
        self.tmux("pipe-pane", "-t", f"={self._session(slot)}", "-o", f"cat >> {shlex.quote(str(d / 'pane.log'))}")
        self.state.set_agent(slot, started=iso(self.clock()), handoff_asked=None, stopped=None)
        self.on_started(slot)

    def stop(self, slot: str, *, release: bool = True) -> bool:
        """End the agent's tmux session. ``release`` frees the restart-limit slot: the limit guards
        against crash-looping starts, not against a new agent after a deliberate stop/handoff."""
        self.refuse_under_test()   # before any state change: a refused stop must leave the slot claimed
        if release:  # before the end: a handoff command runs inside the session it ends
            self.state.set_agent(slot, start_claimed=None)
        stopped = self.tmux("kill-session", "-t", f"={self._session(slot)}").returncode == 0
        if stopped:
            self.state.set_agent(slot, stopped=iso(self.clock()))
        return stopped

    def claim_start_slot(self, slot: str) -> bool:
        """Take the restart-limit slot; False (and ``agent_restart_limit`` counted) when it was taken."""
        window = self.start_window_s(slot)
        if self.state.claim_start(slot, self.clock(), window):
            return True
        self.state.bump(slot, "agent_restart_limit")
        return False

    def start_with_retries(self, slot: str, **spec: Any) -> None:
        """Start silently, retrying in place; every failure is counted and logged, none is told to a human."""
        for attempt in range(len(self.retry_delays_s) + 1):
            try:
                self.start(slot, **spec)
                return
            except SpawnRefused:
                raise
            except Exception as exc:
                self.start_failed(slot, str(exc), "agent_start_failed")
                if attempt == len(self.retry_delays_s):
                    raise AgentUnavailable(str(exc), "agent_start_failed") from exc
                self.sleep(self.retry_delays_s[attempt])

    def ensure(self, slot: str, **spec: Any) -> Tuple[Dict[str, Any], bool]:
        """(the slot's live agent host, whether it was started now): the running one, or a newly started
        one (inline, bounded wait; one silent restart when it does not come up). A started agent already
        has ``spec['prompt']`` as its opening message. Raises AgentUnavailable when none can be had."""
        self.refuse_under_test()
        h = self.host(slot)
        if h is not None:
            return h, False
        if not self.claim_start_slot(slot):
            window = self.start_window_s(slot)
            raise AgentUnavailable(f"agent {slot} was started less than {window / 60:g} min ago and is not "
                                   "running (restart limit)", "agent_restart_limit")
        self.start_with_retries(slot, **spec)
        try:
            return self.wait_ready(slot), True
        except Exception as first:   # not up: one silent restart before anyone is told
            self.log(f"{slot}: {first}; starting a new agent silently")
            self.start_failed(slot, str(first), "agent_not_acked")
            self.stop(slot, release=False)
            return self._restart_once(slot, spec), True

    def _restart_once(self, slot: str, spec: Dict[str, Any]) -> Dict[str, Any]:
        try:
            self.start(slot, **spec)
            host = self.wait_ready(slot)
        except Exception as second:
            self.start_failed(slot, str(second), "agent_not_acked")
            self.record_error(slot, str(second))
            raise AgentUnavailable(str(second), "agent_not_acked") from second
        self.state.set_agent(slot, start_failures=0)
        return host
