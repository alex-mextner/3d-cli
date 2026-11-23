"""Printer reporting and CLI over the shared agent subscription lifecycle.

The shared broker reserves, starts an idle worker, binds its real endpoint and
then delivers immutable observations. This module retains printer policy,
evidence, dry-run reporting and explicit handoff/retirement intent.
It owns no worker lookup, launch, process signal or transport retry.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from errors import ThreeDError, UsageError
from printer_ops.subscriptions import (
    Registry,
    alert_text,
    counter_lines,
    iso,
    names,
    parse,
)
from printer_ops.watch import WARNING, Event, severity_rank
from printer_ops.watch_sinks import LAST_RESORT, Sink
from printer_ops.agent_profile import ensure_shared_profile
from printer_ops.agent_subscriptions import BrokerReceiptError, source_for
from printer_ops.printer_agent_shared import PrinterAgents

SESSION_PREFIX = "3d-printer-agent-"
# Own tmux server: the user's tmux sessions never share it (nor its cgroup), and a watcher
# restart cannot take them down. Its name comes from tmux_socket(): the production state dir
# keeps this plain name, any other state dir (a test HOME) gets its own server.
TMUX_SOCKET = "3d-printer-agent"
# A process-level test with fake binaries must also isolate the shared broker's
# config, state and native authority. Tests once reached a production agent (#399).
ALLOW_UNDER_TEST_ENV = "THREED_TEST_REAL_PRINTER_AGENT"
_REAL_RUN = subprocess.run  # captured at import, so a later monkeypatch of subprocess.run is not mistaken for a fake
AGENT_MIN_SEVERITY = WARNING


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
    except (
        ImportError,
        KeyError,
    ):  # no passwd entry for this uid (some containers): no default install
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
    """Refuse test effects unless every actual shared authority scope is private."""
    why = _under_pytest()
    if why is None:
        return None
    if os.environ.get(ALLOW_UNDER_TEST_ENV) != "1":
        return why
    if tmux_socket() == TMUX_SOCKET:
        return f"{ALLOW_UNDER_TEST_ENV}=1, but the state dir is the production one ({agents_root()})"
    return _shared_test_scope_refusal()


def _scope_is_private(value: str, defaults: tuple[Path, Path]) -> bool:
    path = Path(value)
    if not path.is_absolute():
        return False
    try:
        path = path.resolve()
        return not any(
            path.is_relative_to(default) or default.is_relative_to(path)
            for default in defaults
        )
    except (OSError, RuntimeError):
        return False


def _shared_test_scope_refusal() -> str | None:
    default = _default_agents_root()
    if default is None:
        return "the real user's broker scope cannot be established"
    real_home = default.parents[3]
    defaults = (
        (real_home / ".config").resolve(),
        (real_home / ".local" / "state").resolve(),
    )
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "TG_CTL_CONFIG_DIR"):
        value = os.environ.get(name)
        if not value or not _scope_is_private(value, defaults):
            return f"{name} must name an explicit private test namespace"
    return None


ROLE = """You are the TEMPORARY alert agent for the 3D printer `{printer}`.
No omp session is subscribed to this printer's alerts right now, so you judge them before the
user hears anything. The camera/firmware detectors are noisy: most alerts are false alarms.

Start idle. For each alert delivered by the shared broker:
1. Look at the evidence: open every frame path with your read tool; check
   `3d printer status {printer}`. Delivered observations include their original timestamps.
   Evidence may be bounded; inspect fresh state before acting.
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
It forwards your summary to the selected session. Retirement happens only after actual
acceptance and a fresh idle check; if held, remain subscribed and report that status.
"""


def attach_hint(printer: str) -> str:
    return f"tmux -L {tmux_socket()} attach -t {session_name(printer)}"


def config_note(cwd: Path) -> str:
    """The agent runs in its state dir; a project-local printer-devices.yaml of the watcher
    (which overrides the global one by name) must still apply to its `3d printer` commands."""
    local = cwd / "printer-devices.yaml"
    if not local.is_file():
        return ""
    return (
        f"\nPrinter config: the watcher uses {local}, which overrides the global one. Run every "
        f"`3d printer ...` command from that directory: `cd {shlex.quote(str(cwd))} && 3d printer ...`.\n"
    )


def agent_alert(events: list[Event], printer: str) -> str:
    return alert_text(
        events,
        f"[3d printer alert -> temporary {printer} agent]",
        [
            "You stay subscribed for subsequent observations and their original timestamps."
        ],
    )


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


class PrinterAgentSink(Sink):
    """LAST_RESORT stage: warning+ events no live agent took go to the printer's temporary agent."""

    name = "printer-agent"
    rate = None
    agent = True
    stage = LAST_RESORT

    def __init__(
        self, *, agents: PrinterAgents | None = None, dry_run: bool = False
    ) -> None:
        super().__init__()
        self.agents = agents
        self.dry_run = dry_run

    def close(self, timeout: float) -> None:
        if self.agents is not None:
            self.agents.join(timeout)

    def deliver(self, events: list[Event], suppressed: int = 0) -> list[Event]:
        mine = [
            e
            for e in events
            if severity_rank(e.severity) >= severity_rank(AGENT_MIN_SEVERITY)
        ]
        by_printer: dict[str, list[Event]] = {}
        for e in mine:
            by_printer.setdefault(e.printer, []).append(e)
        reached: list[Event] = []
        for printer, evs in by_printer.items():
            if self._deliver_printer(printer, evs):
                reached += evs
        return reached

    def _deliver_printer(self, printer: str, events: list[Event]) -> bool:
        if self.agents is None:
            self.agents = PrinterAgents()
        agents = self.agents
        if self.dry_run:
            _log(
                f"dry-run temporary {printer} agent ({session_name(printer)}):\n{agent_alert(events, printer)}"
            )
            agents.record_dry_run(printer, events)
            return True
        try:
            what = agents.deliver(printer, events, self.on_unreached)
        except Exception as exc:
            return self._failed(printer, events, agents, exc)
        _log(f"{printer}: {what}")
        receipt = agents.last_receipt(printer)
        if receipt is None or not (receipt.owned or receipt.delivered):
            return False
        if not receipt.delivered:
            self.deferred_events.update(id(event) for event in events)
        return True

    def _failed(
        self, printer: str, events: list[Event], agents: PrinterAgents, exc: Exception
    ) -> bool:
        self.stats.last_error = f"{printer}: {exc}"
        _log(f"{printer}: {exc}")
        agents.record_error(printer, str(exc))
        if isinstance(exc, BrokerReceiptError) and (exc.uncertain or exc.retained):
            self.deferred_events.update(id(event) for event in events)
            return True
        agents.state.bump(printer, "agent_start_failed")
        return False


# ---- CLI ------------------------------------------------------------------------------------

USAGE = """3d printer agent list [--json]
3d printer agent stop PRINTER
3d printer agent handoff PRINTER --summary TEXT

  Printer/kind/severity filters remain in `3d printer subscribe`.
  The shared agent-sub broker owns durable delivery, liveness, idle launch and
  reservation/bind. A pending receipt is retained work, not endpoint acceptance.
  `watch.agent_fallback: false` never creates a replacement worker.

  list      show exact owned endpoints and printer reporting state
            DRY-RUN marks alerts printed without delivery; inspect
            `3d printers doctor PRINTER --check alert-fallback-agent`
  stop      record explicit retirement intent, then ask the shared broker to retire
            only its own idle, drained worker; a busy or unknown worker is held
  handoff   deliver one immutable summary to full-coverage selected subscribers;
            retire only after actual acceptance. A held worker stays subscribed.
            Repeating the same summary safely reuses its original event.

Examples:
  3d printer agent list --json
  3d printer agent stop u1
  3d printer agent handoff u1 --summary 'two false alarms; user not told'"""


def _agent_row(
    agents: PrinterAgents, printer: str, full: dict[str, Any]
) -> dict[str, Any]:
    try:
        host = agents.host(printer)
        live: bool | None = host is not None
        error = None
    except (ThreeDError, RuntimeError) as exc:
        host, live, error = None, None, str(exc)
    return {
        "printer": printer,
        "session": host.get("session_id") if host else None,
        "running": live,
        "live": live,
        "pid": host.get("pid") if host else None,
        "dir": str(agent_dir(printer)),
        "status_command": f"agent-sub status --source {source_for(printer)}",
        "state": full["agents"].get(printer, {}),
        "error": error,
        "counters": full["counters"].get(printer, {}),
    }


def _print_agent(row: dict[str, Any]) -> None:
    state = row["state"]
    observed = {
        True: f"live pid {row['pid']}",
        False: "no owned endpoint",
        None: "ownership unknown",
    }[row["live"]]
    print(
        f"{row['printer']}: {observed}; shared status {state.get('shared_status') or '-'}"
    )
    print(
        f"  last accepted alert {state.get('last_ts') or '-'}; {','.join(state.get('last_kinds') or [])}"
    )
    if state.get("last_error"):
        print(
            f"  last error: {state.get('last_error_ts')} {state['last_error']} "
            f"({state.get('consecutive_errors', 0)} in a row)"
        )
    if row["error"]:
        print(f"  status unavailable: {row['error']}")
    if state.get("dry_run_ts"):
        print(
            f"  DRY-RUN: {state.get('dry_run_events', '?')} alert(s) were swallowed by a `--dry-run` watcher "
            f"at {state['dry_run_ts']}"
        )
        print(
            f"  inspect: 3d printers doctor {row['printer']} --check watch-units-dry-run"
        )
    print(f"  inspect: {row['status_command']}")


def cmd_list(argv: list[str]) -> int:
    _, opts = parse(argv, {"--json"}, "agent list")
    agents = PrinterAgents()
    root = agents_root()
    folders = [p.name for p in root.iterdir() if p.is_dir()] if root.is_dir() else []
    full = agents.state.read()
    rows = [_agent_row(agents, printer, full) for printer in agents.known(folders)]
    if opts.get("--json"):
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0
    if not rows:
        print("no temporary printer agents")
    for line in counter_lines(full["counters"]):
        print(f"delivery failures {line}")
    for row in rows:
        _print_agent(row)
    return 0


def cmd_stop(argv: list[str]) -> int:
    from printer_ops.agent_coordinator import PrinterBroker

    pos, _ = parse(argv, set(), "agent stop")
    if len(pos) != 1:
        raise UsageError(
            "`printer agent stop` takes one PRINTER",
            command="printer",
            remediation=["3d printer agent stop u1"],
        )
    printer = names(pos[0], "PRINTER")[0]
    broker = PrinterBroker()
    broker.retire_domain(printer)
    stopped = PrinterAgents(broker=broker).stop(printer)
    print(
        f"retired the shared {printer} worker"
        if stopped
        else f"{printer} retirement held; the shared worker remains subscribed"
    )
    return 0 if stopped else 1


def _handoff_intent(
    agents: PrinterAgents, broker: Any, printer: str, summary: str
) -> dict[str, Any] | None:
    host = agents.host(printer)
    if host is None:
        return None
    targets = sorted(
        {
            sub.session
            for sub in Registry().load()
            if sub.takes_over(printer) and sub.session != host["session_id"]
        }
    )
    if not targets:
        return None
    key = hashlib.sha256(
        json.dumps([printer, host["session_id"], targets, summary]).encode()
    ).hexdigest()
    return broker.journal.intent(
        "handoff:" + key,
        printer,
        "handoff",
        lambda: {
            "key": key,
            "ts": time.time(),
            "targets": targets,
            "text": f"[3d printer agent handoff] {printer}: {summary}",
        },
    )


def cmd_handoff(argv: list[str]) -> int:
    from printer_ops.agent_coordinator import PrinterBroker

    pos, opts = parse(argv, {"--summary"}, "agent handoff")
    summary = str(opts.get("--summary") or "").strip()
    if len(pos) != 1 or not summary:
        raise UsageError(
            "`printer agent handoff` takes one PRINTER and --summary TEXT",
            command="printer",
            remediation=[
                "3d printer agent handoff u1 --summary 'one false alarm; user not told'"
            ],
        )
    printer = names(pos[0], "PRINTER")[0]
    broker = PrinterBroker()
    broker.guard()
    agents = PrinterAgents(broker=broker)
    intent = _handoff_intent(agents, broker, printer, summary)
    if intent is None:
        print(
            f"no verified owned worker and full-coverage recipient for {printer}; retirement held",
            file=sys.stderr,
        )
        return 1
    event = Event(
        printer,
        "agent_handoff",
        "info",
        intent["text"],
        key=intent["key"],
        ts=intent["ts"],
    )
    receipt = broker.deliver(
        printer,
        [event],
        intent["text"],
        recipients=intent["targets"],
        purpose="handoff-summary",
    )
    if not receipt.delivered:
        print(
            f"{printer} summary delivery {receipt.status}; retirement held",
            file=sys.stderr,
        )
        return 1
    broker.retire_domain(printer)
    agents.state.set_agent(printer, handed_over=iso(agents.clock()))
    retired = agents.stop(printer)
    print(
        f"{printer} summary accepted; "
        + (
            "owned worker retired"
            if retired
            else "retirement held; worker stays subscribed"
        )
    )
    return 0 if retired else 1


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
    raise UsageError(
        f"unknown `printer agent` subcommand {sub!r}",
        command="printer",
        remediation=["Use list, stop or handoff — see `3d printer agent --help`."],
    )


__all__ = [
    "ALLOW_UNDER_TEST_ENV",
    "USAGE",
    "AgentUnavailable",
    "PrinterAgentSink",
    "PrinterAgents",
    "agent_alert",
    "agent_dir",
    "ensure_shared_profile",
    "record_event",
    "run",
    "session_name",
    "spawn_refusal",
    "tmux_socket",
]
