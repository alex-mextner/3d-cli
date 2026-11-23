"""Read-only fallback diagnosis using shared agent ownership and domain delivery evidence.

A live explicit observer makes fallback unnecessary. Otherwise query agent-sub once:
only its exact owned endpoint proves a running worker, and only positive native
vacancy proves no current owner. Unknown or pending status never claims delivery.
Existing watcher, error and dry-run evidence remains independent of worker liveness.
The doctor never launches, retires, attaches to or kills a worker.
"""

from __future__ import annotations

import datetime
import glob
import json
import shlex
from collections.abc import Mapping
from pathlib import Path

from printer_doctor.checks.alerts import watched_printer
from printer_doctor.context import Context
from printer_doctor.model import (
    CannotSee,
    Check,
    CheckResult,
    Fix,
    JsonValue,
    Verdict,
    command,
)

GRACE_S = 150.0  # an agent needs up to READY_TIMEOUT_S (90 s) to come up before it gets the alert


def _epoch(value: JsonValue) -> float | None:
    """Seconds since the epoch of an ISO time (state, heartbeat) or an epoch number (vision status)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return (
        datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
        .astimezone()
        .isoformat(timespec="seconds")
    )


def _warning_or_worse(severity: JsonValue) -> bool:
    return severity in ("warning", "critical")


def _read_json(path: Path) -> Mapping[str, JsonValue] | None:
    try:
        data: JsonValue = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, Mapping) else None


def newest_watcher_alert(state_dir: Path, printer: str) -> dict[str, JsonValue] | None:
    """The newest warning+ event the watchers recorded for `printer`: heartbeat files
    (`watch/*.json`, `printers.<printer>.last_event`) and the vision status (`vision/<printer>.json`,
    `last_event`). None when no file names one."""
    found: list[tuple[float, dict[str, JsonValue]]] = []

    def consider(event: JsonValue, source: Path) -> None:
        if not isinstance(event, Mapping) or not _warning_or_worse(
            event.get("severity")
        ):
            return
        ts = _epoch(event.get("ts"))
        if ts is not None:
            found.append((ts, {"ts": _iso(ts), "kind": event.get("kind"), "severity": event.get("severity"),
                               "source": str(source)}))  # fmt: skip

    for path in sorted(glob.glob(str(state_dir / "watch" / "*.json"))):
        beat = _read_json(Path(path))
        printers = beat.get("printers") if beat else None
        row = printers.get(printer) if isinstance(printers, Mapping) else None
        if isinstance(row, Mapping):
            consider(row.get("last_event"), Path(path))
    vision = _read_json(state_dir / "vision" / f"{printer}.json")
    if vision:
        consider(vision.get("last_event"), state_dir / "vision" / f"{printer}.json")
    return max(found, key=lambda item: item[0])[1] if found else None


def _events_mtime(state_dir: Path, printer: str) -> float | None:
    try:
        return (state_dir / "printer-agents" / printer / "events.jsonl").stat().st_mtime
    except OSError:
        return None


def _observer_result(ctx: Context) -> Verdict | None:
    covering = [h for h in ctx.subscription_health() if h.sub.covers(ctx.name)]
    live = [h for h in covering if h.takes_alerts_for(ctx.name)]
    if live:
        return Verdict.ok(
            "a live subscriber takes the alerts, the temporary agent is not needed: "
            + ", ".join(h.sub.id for h in live),
            subscribers=[h.sub.id for h in live],
        )
    unknown = [h for h in covering if h.live is None]
    if unknown:
        raise CannotSee(
            f"cannot tell whether the subscribed sessions are live ({unknown[0].live_detail})"
        )
    return None


def _owned_running(status: Mapping[str, JsonValue]) -> bool | None:
    owned, native = status.get("owned"), status.get("native")
    if not isinstance(native, Mapping):
        return None
    if native.get("state") == "vacant" and (
        owned is None or isinstance(owned, Mapping) and owned.get("state") == "absent"
    ):
        return False
    if native.get("state") != "bound" or not isinstance(owned, Mapping):
        return None
    if owned.get("state") != "present" or owned.get("owned") is not True:
        return None
    endpoint = owned.get("endpoint")
    if not isinstance(endpoint, Mapping):
        return None
    identity = all(
        isinstance(endpoint.get(key), str) and endpoint[key]
        for key in ("session_id", "instance_id")
    )
    pid = endpoint.get("pid")
    return True if identity and type(pid) is int and pid > 0 else None


def _shared_status(ctx: Context) -> tuple[bool | None, dict[str, JsonValue]]:
    from printer_ops.agent_subscriptions import BrokerReceiptError, source_for

    try:
        status = ctx.printer_agents().broker.status(ctx.name)
    except BrokerReceiptError as exc:
        return None, {"reason": str(exc)}
    if (
        type(status.get("protocol_version")) is not int
        or status["protocol_version"] != 1
        or status.get("source") != source_for(ctx.name)
    ):
        return None, {"reason": "shared status identity or protocol is unconfirmed"}
    return _owned_running(status), {
        "native": status.get("native"),
        "owned": status.get("owned"),
        "pending_deadline": status.get("pending_deadline"),
    }


def _last_error(row: Mapping[str, JsonValue], last_ok: float | None) -> str | None:
    last_bad = _epoch(row.get("last_error_ts"))
    if (
        not row.get("last_error")
        or last_bad is None
        or (last_ok is not None and last_bad <= last_ok)
    ):
        return None
    errors = row.get("consecutive_errors")
    streak = f" ({errors} in a row)" if type(errors) is int and errors > 1 else ""
    return f"the last start / delivery failed and no alert reached an agent since{streak}: {row.get('last_error')}"


def _watcher_problem(
    row: Mapping[str, JsonValue],
    watcher: Mapping[str, JsonValue] | None,
    last_ok: float | None,
) -> tuple[str | None, float | None]:
    watcher_ts = _epoch(watcher.get("ts")) if watcher else None
    if watcher_ts is None or (last_ok is not None and watcher_ts - last_ok <= GRACE_S):
        return None, None
    lag = watcher_ts - (last_ok if last_ok is not None else 0.0)
    since = "ever" if last_ok is None else f"since {_iso(last_ok)}"
    dry_ts = _epoch(row.get("dry_run_ts"))
    if (
        dry_ts is not None
        and dry_ts >= watcher_ts - GRACE_S
        and (last_ok is None or dry_ts > last_ok)
    ):
        return (
            f"a watcher running with --dry-run swallowed {row.get('dry_run_events', '?')} alert(s) (last "
            f"{row.get('dry_run_ts')}): it prints them and starts no agent; the watcher's newest warning+ alert "
            f"({watcher.get('kind') if watcher else None}) is {_iso(watcher_ts)}, the agent took none {since}",
            lag,
        )
    return (
        f"the watcher's newest warning+ alert ({watcher.get('kind') if watcher else None}, {_iso(watcher_ts)}) "
        f"never reached the agent: its last alert was {since if last_ok is None else _iso(last_ok)}",
        lag,
    )


def _run(ctx: Context) -> Verdict:
    if (observer := _observer_result(ctx)) is not None:
        return observer
    installed = ctx.tool("agent-sub")
    row = ctx.printer_agents().state.agent(ctx.name)
    running, shared = _shared_status(ctx) if installed else (None, {})
    state_dir = ctx.state_dir()
    last_ok = _epoch(row.get("last_ts"))
    watcher = newest_watcher_alert(state_dir, ctx.name)
    watcher_problem, lag = _watcher_problem(row, watcher, last_ok)
    problems = [
        problem for problem in (_last_error(row, last_ok), watcher_problem) if problem
    ]
    if not installed:
        problems.insert(
            0,
            "agent-sub is not installed: the common broker owns repair-agent delivery and launch",
        )
    evidence: dict[str, JsonValue] = {
        "agent_sub": installed,
        "shared": shared,
        "agent": {
            "running": running,
            "last_alert": _iso(last_ok),
            "last_kinds": row.get("last_kinds"),
            "last_error": row.get("last_error"),
            "last_error_ts": row.get("last_error_ts"),
            "consecutive_errors": row.get("consecutive_errors"),
            "dry_run_ts": row.get("dry_run_ts"),
            "dry_run_events": row.get("dry_run_events"),
            "events_jsonl_mtime": _iso(_events_mtime(state_dir, ctx.name)),
        },
        "watcher_newest_alert": watcher,
        "agent_lag_s": None if lag is None else round(lag),
        "problems": problems,
    }
    if problems:
        return Verdict.fail(
            "no live subscriber and fallback delivery cannot be relied on: "
            + "; ".join(problems),
            "error",
            **evidence,
        )
    if shared.get("pending_deadline") is not None:
        return Verdict.skip(
            "shared delivery is pending; endpoint acceptance is not confirmed",
            **evidence,
        )
    if running is None:
        return Verdict.skip(
            "cannot confirm shared agent ownership or availability", **evidence
        )
    state = (
        "verified owned worker running"
        if running
        else "shared source is vacant; no owned worker"
    )
    seen = f", last alert {_iso(last_ok)}" if last_ok else ", no alert yet"
    return Verdict.ok(
        f"no fallback delivery failure observed ({state}{seen})", **evidence
    )


def _steps(ctx: Context, result: CheckResult) -> list[str]:
    from printer_ops.agent_subscriptions import source_for

    name = shlex.quote(ctx.name)
    steps: list[str] = []
    if not ctx.tool("agent-sub"):
        steps.append(
            "Install the shared agent-sub dependency using the project's normal provisioning; then re-run this check."
        )
    agent = result.evidence.get("agent")
    dry = isinstance(agent, Mapping) and agent.get("dry_run_ts")
    if dry:
        steps += [
            "A watcher runs with --dry-run: see the unit's arguments, then remove the flag and restart it:",
            command(
                f"systemctl --user cat 3d-printer-watch@{name}.service 3d-printer-vision@{name}.service"
            ),
            command(f"3d printer vision doctor {name}"),
        ]
    steps += [
        "Inspect the shared source and its pending delivery before changing anything:",
        command(f"agent-sub status --source {shlex.quote(source_for(ctx.name))}"),
        command("3d printer agent list"),
        "Explicit retirement is safe only after work drains; the broker reports held for busy or uncertain ownership:",
        command(f"3d printer agent stop {name}"),
        "Or subscribe a LIVE omp session (list the live sessions first):",
        command("omp-steer list"),
        f"then: 3d printer subscribe --session SESSION_ID --printer {name}",
    ]
    return steps


CHECKS = (
    Check(
        id="alert-fallback-agent",
        title="with no live subscriber, the temporary printer agent can take the alerts",
        severity="error",
        applies_to="printers with a watcher (a camera, or `watch:` settings); reads shared ownership, the agent state and the watcher's state files, not the printer",
        contacts_printer=False,
        applies=watched_printer,
        run=_run,
        fix=Fix(
            "manual-only",
            "inspect shared status, remove --dry-run from the watcher unit, request safe retirement, or subscribe a live session",
            _steps,
        ),
    ),
)

__all__ = ["CHECKS", "GRACE_S", "newest_watcher_alert"]
