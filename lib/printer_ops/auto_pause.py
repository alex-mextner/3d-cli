"""auto_pause.py — configured native pause protection (#529, #780).

WHAT: a qualified critical finding may pause the CURRENT print through the adapter's
normal pause path before observer/notification delivery. Telegram is not a safety dependency.
`resolve_policy` decides at startup whether a printer may ever be paused this way,
`qualifying_event` picks the few high-confidence critical findings that justify it, and
`AutoPauser.pause` does the single bound, claimed, verified pause.

WHY: a spaghetti print left running for hours wastes filament and can damage the hotend, but
a pause is always safe to undo and a wrong cancel is not. So the only motion command here is
the native PAUSE, the evidence bar equals `printer guard`'s (verified, vetoed-by-CLIP-safe
spaghetti; a confidently detected detached part), and the person decides about resume/cancel.

ACCESSED VIA: the staged delivery sinks of `3d printer watch` / `3d printer vision`
(printer_ops/watch_sinks.py) call `AutoPauser.pause` before the agent stage; the opt-in
`watch.pause_without_agent` key is read through `resolve_policy`.

INVARIANTS:
- Only `adapter.pause()` is ever sent; never cancel, resume, start or G-code. Never a retry.
- Vision is once per job, across processes AND across both pausers: the exclusive claim file
  `<state>/guard/NAME-JOBID.json` is the one `printer guard` uses; it stays after pause() is
  entered, whatever the outcome.
- Physical runout uses separate per-sensor episode claims. Only a verified pause followed
  by fresh verified physical presence and a later absence after resume rearms; old claims
  remain. Failed/unknown sends are never retried. Known-unsent read failures may be retried
  on a fresh, rate-limited detector alarm.
- The job is re-bound from the printer's own state and history at the moment of the pause
  (printing, newest in_progress record == current file, event not older than the job start).
- A printer owned by someone else, or one we cannot fully control, is never paused: an explicit
  `critical-only` for it fails loudly at startup instead of being honoured.
- `pause` never raises for adapter/filesystem trouble; it returns a PauseResult saying what
  did (not) happen. A failed journal write never changes the pause outcome.
- stdlib only at import time.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from errors import InvalidArgument
from printer_ops.base import PAUSED, PRINTING, Adapter, JobRecord
from printer_ops.guard import _NAME, POLICY_VERSION, _sync_directory, _write_result
from printer_ops.vision import VETO_RATIO
from printer_ops.watch import CRITICAL, WARNING, Event

if TYPE_CHECKING:
    from printer_ops.devices import Device
    from printops.fleet import Fleet

POLICIES = ("critical-only", "off")
POLL_S = 0.5
SOURCE = "watch_auto_pause"
ACTOR = "3d-printer-watch (auto pause without agent)"
JOURNAL_COMMAND = "3d printer watch (pause_without_agent)"
VERIFIED_BOX_MIN = 0.5


def _number(value: object) -> float | None:
    """A finite real number (bool is not one), else None."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        return None
    return float(value)


def _verified_spaghetti(e: Event) -> bool:
    """The evidence bar of `PauseGuard.observe`: the verifier ran, kept at least VETO_RATIO of
    the raw score, and one region is verified as a failure."""
    p, q = _number(e.data.get("p")), _number(e.data.get("q"))
    if p is None or q is None or q < VETO_RATIO * p:
        return False
    boxes = e.data.get("boxes")
    if not isinstance(boxes, list):
        return False
    for box in boxes:
        verified = _number(box.get("verified")) if isinstance(box, dict) else None
        if verified is not None and verified >= VERIFIED_BOX_MIN:
            return True
    return False


def _confident_detach(e: Event) -> bool:
    return e.data.get("confidence") != "low"


def _confirmed_filament_absent(e: Event) -> bool:
    """Only physical presence evidence on the current path, never an encoder's initial false."""
    from printer_ops.filament_sensors import SENSOR_PREFIXES

    sensor = e.data.get("sensor")
    associated = e.data.get("sensor_extruder")
    active = e.data.get("active_extruder")
    return (
        isinstance(sensor, str) and sensor.startswith(SENSOR_PREFIXES)
        and e.data.get("presence") is True and e.data.get("enabled") is True
        and e.data.get("detected") is False and e.data.get("state") == PRINTING
        and isinstance(e.data.get("file"), str) and bool(e.data["file"])
        and (associated is None or associated == active)
    )


# The ONE table of what may pause a print unattended: event kind -> extra evidence check (all of
# them also need severity critical). A new kind (the D5 "dangerous" preflight kinds) is one line.
QUALIFYING: Mapping[str, Callable[[Event], bool]] = {
    "filament": _confirmed_filament_absent,
    "vision_spaghetti": _verified_spaghetti,
    "vision_part_detached": _confident_detach,
}


def qualifying_event(
    events: list[Event], *, now: float, max_age_s: float = 600.0
) -> Event | None:
    """The newest event that justifies a pause, or None (module doc, INVARIANTS)."""
    best: Event | None = None
    for e in events:
        check = QUALIFYING.get(e.kind)
        if check is None or e.severity != CRITICAL or not check(e):
            continue
        if not math.isfinite(e.ts) or now - e.ts > max_age_s:
            continue
        if best is None or e.ts > best.ts:
            best = e
    return best


def resolve_policy(
    device: Device, configured: object | None, *, fleet: Fleet | None = None
) -> str:
    """`critical-only` or `off` for `<printer>.watch.pause_without_agent` (`configured`, None =
    unset). Unset enables it only for our own, fully controlled Moonraker printer with a camera;
    an explicit `critical-only` for anything else raises InvalidArgument (exit 2)."""
    from printer_ops.camera import camera_spec

    if configured is not None and configured not in POLICIES:
        raise InvalidArgument(
            f"{device.name}.watch.pause_without_agent",
            str(configured),
            POLICIES,
            command="printer watch",
        )
    if configured == "off":
        return "off"
    if fleet is None:
        from printops.fleet import load_fleet

        fleet = load_fleet()
    entry = fleet.printers.get(device.name) if fleet is not None else None
    own_full = entry is not None and entry.owner == "own" and entry.access == "full"
    controllable = device.access == "full" and device.adapter == "moonraker"
    if configured is None:
        return (
            "critical-only"
            if own_full and controllable and camera_spec(device).present
            else "off"
        )
    if not controllable or (entry is not None and not own_full):
        why = (
            f"owner {entry.owner}, access {entry.access}"
            if entry is not None and not own_full
            else f"adapter {device.adapter}, access {device.access}"
        )
        raise InvalidArgument(
            f"{device.name}.watch.pause_without_agent",
            "critical-only",
            ["off"],
            command="printer watch",
            extra=(
                f"{device.name} cannot be paused unattended ({why}): only our own fully controlled "
                "Moonraker printers can. Set pause_without_agent: off or remove the key."
            ),
        )
    return "critical-only"


@dataclass(frozen=True)
class PauseResult:
    printer: str
    outcome: str  # paused | pause_unverified | failed | skipped
    detail: str  # one plain sentence: why / what happened (no secrets)
    job_id: str | None
    filename: str | None
    event: Event  # the qualifying event
    frame: str | None  # first frame path of the event that exists on disk
    webui: str | None = None  # http://HOST of the printer (Fluidd/Mainsail), for the resume hint

    def to_event(self) -> Event:
        severity = (
            CRITICAL if self.outcome in ("failed", "pause_unverified") else WARNING
        )
        what = {
            "paused": "paused the print under the configured protection policy",
            "pause_unverified": "asked the printer to pause but it did not confirm",
            "failed": "could NOT pause the print",
            "skipped": "did not pause the print",
        }[self.outcome]
        return Event(
            self.printer,
            "auto_pause",
            severity,
            f"watcher {what}: {self.detail}",
            {
                "outcome": self.outcome,
                "detail": self.detail,
                "job_id": self.job_id,
                "filename": self.filename,
                "trigger_kind": self.event.kind,
                "trigger_key": self.event.key
                or f"{self.event.printer}:{self.event.kind}",
                "frame": self.frame,
                "webui": self.webui,
                "pause_lines": self.message().splitlines()[1:3],
            },
            key=f"{self.printer}:auto_pause:{self.job_id or 'none'}:{self.outcome}:{self.event.key}",
            ts=self.event.ts,
        )

    def message(self) -> str:
        lines = [f"{self.printer}: {self.event.text}"]
        if self.outcome == "paused":
            lines.append(
                "The configured protection PAUSED the print "
                f"({self.filename or 'current job'})."
            )
            where = f" at {self.webui}" if self.webui else ""
            lines.append(
                f"To resume: on the printer's touchscreen or in Fluidd/Mainsail{where} press Resume, "
                "or Cancel there. The watcher never resumes or cancels by itself."
            )
        elif self.outcome == "skipped":
            lines.append(f"The watcher did not pause the print: {self.detail}")
        else:
            lines.append(f"The watcher could NOT pause the print: {self.detail}")
            lines.append("Check the printer now.")
        if self.frame:
            lines.append(f"Frame: {self.frame}")
        return "\n".join(lines)


def default_claim_dir() -> Path:
    """Where `printer guard` keeps NAME-JOBID.json claims (vision_detect.run_guard)."""
    from cli.paths import state_dir

    return state_dir() / "guard"


def _first_frame(event: Event) -> str | None:
    from printer_ops.subscriptions import frames_of

    return next((f for f in frames_of(event) if Path(f).is_file()), None)


def _utc(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


@dataclass
class _Attempt:
    printer: str
    event: Event
    frame: str | None
    job_id: str | None = None
    filename: str | None = None
    webui: str | None = None

    def result(self, outcome: str, detail: str) -> PauseResult:
        return PauseResult(self.printer, outcome, detail, self.job_id, self.filename,
                           self.event, self.frame, self.webui)


class _PauseBlocked(Exception):
    def __init__(self, outcome: str, detail: str) -> None:
        super().__init__(detail)
        self.outcome = outcome


def _native_record(adapter: Adapter, printer: str, filename: str | None) -> JobRecord:
    try:
        jobs = adapter.history(1)
    except Exception as exc:
        raise _PauseBlocked("failed", f"cannot read the job history: {str(exc)[:200]}") from exc
    record = jobs[0] if jobs else None
    if (
        record is None or record.status != "in_progress" or not record.job_id
        or not filename or record.filename != filename or _number(record.start_time) is None
        or not _NAME.fullmatch(record.job_id) or not _NAME.fullmatch(printer)
    ):
        raise _PauseBlocked("skipped", "cannot bind the current job to the printer's history, "
                            "so a durable pause claim cannot be guaranteed")
    return record


def _same_live_file(raw: dict[str, Any] | None, filename: str | None, states: tuple[str, ...]) -> bool:
    ps = raw.get("print_stats") if raw is not None else None
    return isinstance(ps, dict) and bool(filename) and ps.get("filename") == filename and ps.get("state") in states


def _present_event(event: Event, now: float, max_age_s: float) -> bool:
    return (
        event.kind == "filament_present" and event.data.get("presence") is True
        and event.data.get("detected") is True and event.data.get("enabled") is True
        and isinstance(event.data.get("sensor"), str)
        and math.isfinite(event.ts) and 0 <= now - event.ts <= max_age_s
    )


def _pause_outcome(paused: bool, acknowledged: bool, error: str | None, verify_s: float) -> tuple[str, str]:
    if paused:
        detail = (f"the printer reports paused (the pause request failed: {error})"
                  if error and not acknowledged else "the printer reports paused")
        return "paused", detail
    if acknowledged:
        return "pause_unverified", f"the pause request was accepted but the printer was not paused after {verify_s:g} s"
    return "failed", f"the pause request failed: {error}"


class AutoPauser:
    def __init__(
        self,
        printer: str,
        *,
        adapter: Callable[[], Adapter] | None = None,
        claim_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        verify_s: float = 8.0,
        max_event_age_s: float = 600.0,
    ) -> None:
        self.printer = printer
        self._make_adapter = adapter or self._default_adapter
        self.claim_dir = claim_dir
        self.clock, self.sleep = clock, sleep
        self.verify_s, self.max_event_age_s = verify_s, max_event_age_s

    def _default_adapter(self) -> Adapter:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            # The fleet registry names the real printers: a test that reaches this default would pause one.
            raise RuntimeError("refusing to contact a printer from a test: inject adapter=")
        from printer_ops import make_adapter
        from printer_ops.devices import get_device

        return make_adapter(get_device(self.printer))

    def _record_filament_presence(self, events: list[Event]) -> None:
        """A fresh verified reload may rearm only a previously confirmed-paused episode."""
        from printer_ops.filament_episodes import has_recoverable_pause

        try:
            present = [e for e in events if _present_event(e, self.clock(), self.max_event_age_s)
                       and has_recoverable_pause(self.claim_dir or default_claim_dir(), self.printer,
                                                 str(e.data["sensor"]), str(e.data.get("file") or ""))]
            if present:
                self._verify_filament_recovery(present)
        except Exception as exc:
            print(f"{self.printer}: filament recovery could not be verified: {exc}", file=sys.stderr)

    def _verify_filament_recovery(self, present: list[Event]) -> None:
        from printer_ops.filament_episodes import record_verified_present
        from printer_ops.filament_sensors import current_presence

        adapter = self._make_adapter()
        status = adapter.status()
        fresh = adapter.filament_status()
        record = _native_record(adapter, self.printer, status.filename)
        if fresh is None or not _same_live_file(fresh, status.filename, (PRINTING, PAUSED)):
            return
        assert record.start_time is not None and record.job_id is not None
        for event in present:
            sensor = str(event.data["sensor"])
            if (event.data.get("file") == status.filename and event.ts >= record.start_time
                    and current_presence(fresh, sensor, detected=True)):
                record_verified_present(
                    self.claim_dir or default_claim_dir(), self.printer, record.job_id, sensor,
                    filename=record.filename, job_start_time=record.start_time, observed_at=self.clock(),
                )

    def pause(self, events: list[Event]) -> PauseResult | None:
        events = [e for e in events if e.printer == self.printer]
        self._record_filament_presence(events)
        event = qualifying_event(
            events, now=self.clock(), max_age_s=self.max_event_age_s
        )
        if event is None:
            return None
        attempt = _Attempt(self.printer, event, _first_frame(event))
        try:
            return self._pause_current(attempt)
        except _PauseBlocked as exc:
            return attempt.result(exc.outcome, str(exc))
        except Exception as exc:
            return attempt.result("failed", f"automatic pause failed: {str(exc)[:200]}")

    def _connect(self, attempt: _Attempt) -> Adapter:
        try:
            adapter = self._make_adapter()
        except Exception as exc:
            raise _PauseBlocked("failed", f"cannot reach the printer: {str(exc)[:200]}") from exc
        attempt.webui = f"http://{adapter.host}"
        return adapter

    @staticmethod
    def _check_filament(adapter: Adapter, event: Event, filename: str | None) -> None:
        if event.kind != "filament":
            return
        from printer_ops.filament_sensors import current_absence

        if event.data.get("file") != filename:
            raise _PauseBlocked("skipped", "filament alert belongs to another file")
        try:
            fresh = adapter.filament_status()
        except Exception as exc:
            raise _PauseBlocked("failed", f"cannot recheck physical filament: {str(exc)[:200]}") from exc
        if (
            fresh is None or not _same_live_file(fresh, filename, (PRINTING,))
            or not current_absence(fresh, str(event.data["sensor"]))
        ):
            raise _PauseBlocked("skipped", "physical absence is no longer confirmed on this job's active path")

    def _bind_current(self, adapter: Adapter, attempt: _Attempt) -> JobRecord:
        try:
            status = adapter.status()
        except Exception as exc:
            raise _PauseBlocked("failed", f"cannot read the printer state: {str(exc)[:200]}") from exc
        if status.state != PRINTING:
            raise _PauseBlocked("skipped", f"the printer is {status.state}, not printing")
        self._check_filament(adapter, attempt.event, status.filename)
        record = _native_record(adapter, self.printer, status.filename)
        attempt.job_id, attempt.filename = record.job_id, record.filename
        assert record.start_time is not None
        if attempt.event.ts < record.start_time:
            raise _PauseBlocked("skipped", "the alert is older than the current job's start")
        return record

    def _claim_path(self, event: Event, record: JobRecord) -> Path:
        claim_dir = self.claim_dir or default_claim_dir()
        claim_path = claim_dir / f"{self.printer}-{record.job_id}.json"
        if event.kind == "filament":
            from printer_ops.filament_episodes import claim_path_for_absence

            assert record.start_time is not None and record.job_id is not None
            try:
                claim_path = claim_path_for_absence(
                    claim_dir, self.printer, record.job_id, str(event.data["sensor"]),
                    filename=record.filename, job_start_time=record.start_time, observed_at=self.clock(),
                )
            except (OSError, ValueError) as exc:
                raise _PauseBlocked("failed", f"cannot bind a filament episode, nothing was sent: {exc}") from exc
        return claim_path

    def _claim_payload(self, attempt: _Attempt, record: JobRecord) -> dict[str, Any]:
        return {
            "printer": self.printer,
            "job_id": record.job_id,
            "filename": record.filename,
            "start_time": record.start_time,
            "ts": self.clock(),
            "outcome": "pause_requested",
            "terminal": False,
            "action": "pause",
            "authorized": True,
            "dry_run": False,
            "pid": os.getpid(),
            "policy_version": POLICY_VERSION,
            "source": SOURCE,
            "trigger_kind": attempt.event.kind,
            "frame": attempt.frame,
            "sensor": attempt.event.data.get("sensor") if attempt.event.kind == "filament" else None,
        }

    @staticmethod
    def _create_claim(claim_path: Path, payload: dict[str, Any]) -> os.stat_result:
        try:
            claim_path.parent.mkdir(parents=True, exist_ok=True)
            stream = claim_path.open("x")
        except FileExistsError as exc:
            raise _PauseBlocked("skipped", f"a pause was already attempted for this job or episode; see {claim_path}") from exc
        except OSError as exc:
            raise _PauseBlocked("failed", f"cannot create the pause claim, nothing was sent: {exc.strerror or exc}") from exc
        with stream:
            claim = os.fstat(stream.fileno())
            json.dump(payload, stream, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(claim_path.parent)
        return claim

    def _send_and_verify(self, adapter: Adapter) -> tuple[str, str, bool, str | None]:
        acknowledged, error = False, None
        try:
            adapter.pause()
            acknowledged = True
        except (
            Exception
        ) as exc:  # refusal, comm error or bug: never retried, the claim stays
            error = str(exc)[:200]
        deadline = self.clock() + self.verify_s
        paused = False
        while True:
            try:
                paused = adapter.status().state == PAUSED
            except Exception as exc:
                error = error or str(exc)[:200]
            if paused or self.clock() >= deadline:
                break
            self.sleep(POLL_S)
        outcome, detail = _pause_outcome(paused, acknowledged, error, self.verify_s)
        return outcome, detail, acknowledged, error

    def _pause_current(self, attempt: _Attempt) -> PauseResult:
        adapter = self._connect(attempt)
        record = self._bind_current(adapter, attempt)
        claim_path = self._claim_path(attempt.event, record)
        payload = self._claim_payload(attempt, record)
        claim = self._create_claim(claim_path, payload)
        outcome, detail, acknowledged, error = self._send_and_verify(adapter)
        final = {
            **payload,
            "ts": self.clock(),
            "outcome": outcome,
            "terminal": True,
            "pause_acknowledged": acknowledged,
            "error": error,
        }
        try:
            current = claim_path.lstat()
            if (current.st_dev, current.st_ino) == (claim.st_dev, claim.st_ino):
                _write_result(claim_path, final)
        except OSError as exc:
            detail += f"; the claim file could not be updated: {exc.strerror or exc}"
        try:
            assert record.job_id is not None
            self._journal(outcome, record.job_id, record.filename, attempt.frame, claim_path)
        except Exception as exc:  # the pause stands; the journal is bookkeeping
            print(
                f"auto-pause: {self.printer}: settings journal write failed: {exc}",
                file=sys.stderr,
            )
            detail += (
                f"; the settings journal line could not be written: {str(exc)[:120]}"
            )
        return attempt.result(outcome, detail)

    def _journal(
        self, outcome: str, job_id: str, filename: str, frame: str | None, claim: Path
    ) -> None:
        from printops import history_buffer
        from printops.printer_task_buffer import uuid7

        stamp = _utc(self.clock())
        paused = outcome == "paused"
        history_buffer.append(
            self.printer,
            {
                "uid": uuid7(),
                "schema": history_buffer.SCHEMA,
                "printer": self.printer,
                "at": stamp,
                "recorded_at": stamp,
                "actor": ACTOR,
                "kind": "other",
                "key": "print.pause",
                "old": {"state": "printing"},
                "new": {"state": "paused" if paused else "printing"},
                "status": "observed" if paused else "measured_not_applied",
                "source": SOURCE,
                "command": JOURNAL_COMMAND,
                "job_id": job_id,
                "filename": filename,
                "evidence": [x for x in (frame, str(claim), job_id) if x],
            },
        )
