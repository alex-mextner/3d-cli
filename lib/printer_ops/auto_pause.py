"""auto_pause.py — guarded automatic print protection (#529, #779).

WHAT: a critical detector finding or a verified, job-bound OMP camera review can authorize
one pause of the CURRENT print through the adapter's normal pause path. Alert delivery and
its observer receipts remain separate from this hardware decision. `resolve_policy` decides
at startup whether a printer may be paused, `qualifying_event` validates fresh evidence, and
`AutoPauser.pause` binds the job, creates the exclusive claim, rechecks and verifies PAUSE.

WHY: a spaghetti print left running for hours wastes filament and can damage the hotend, but
a pause is always safe to undo and a wrong cancel is not. So the only motion command here is
the native PAUSE, the evidence bar equals `printer guard`'s (verified, vetoed-by-CLIP-safe
spaghetti; a confidently detected detached part) or a verified camera-review decision.
A person decides about resume/cancel.

ACCESSED VIA: the protection stage of `3d printer watch` / `3d printer vision`
(printer_ops/watch_sinks.py) calls `AutoPauser.pause`; the existing `watch.pause_without_agent`
configuration key is read through `resolve_policy`.

INVARIANTS:
- Only `adapter.pause()` is ever sent; never cancel, resume, start or G-code. Never a retry.
- Vision acts once per job across processes and both pausers. Physical filament absence
  uses a per-sensor episode; only verified reload and resume rearm a confirmed pause.
  The exclusive vision claim file
  `<state>/guard/NAME-JOBID.json` is the one `printer guard` uses; it stays after pause() is
  entered, whatever the outcome. A known refusal before entering pause() is durably audited,
  then only this invocation's inode-owned claim is released so fresh evidence can be acted on.
- The job is re-bound from the printer's own state and history at the moment of the pause
  (printing, newest in_progress record == current file, fresh event from this printer).
  Events carrying native capture proof use the shared capture validator and exact current
  job identity at both action boundaries. OMP decisions also revalidate saved review evidence.
  Neither compares host capture time with the native printer clock. Legacy detector events
  without this protocol retain the existing check against the native job start.
- A printer owned by someone else, or one we cannot fully control, is never paused: an explicit
  `critical-only` for it fails loudly at startup instead of being honoured.
- `pause` never raises for adapter/filesystem trouble; it returns a PauseResult saying what
  did (not) happen. A failed journal write never changes the pause outcome.
- stdlib only at import time.
"""

from __future__ import annotations

import datetime
import errno
import json
import math
import os
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from errors import InvalidArgument
from printer_ops.base import (
    PAUSED, PRINTING, Adapter, JobRecord, PrinterCommError, PrinterRefused, PrinterStatus,
    UnsupportedOperation,
)
from printer_ops.guard import _NAME, POLICY_VERSION, _sync_directory, _write_result
from printer_ops.vision import VETO_RATIO
from printer_ops.watch import CRITICAL, WARNING, Event

if TYPE_CHECKING:
    from printer_ops.devices import Device
    from printops.fleet import Fleet, FleetPrinter

POLICIES = ("critical-only", "off")
POLL_S = 0.5
SOURCE = "watch_auto_pause"
ACTOR = "3d-printer-watch (automatic print protection)"
JOURNAL_COMMAND = "3d printer watch"
VERIFIED_BOX_MIN = 0.5
REVIEW_KIND = "vision_review_confirmed"
REVIEW_LINKS = ("review_request_id", "review_result", "review_request")
CAPTURE_FIELDS = ("native_binding", "native_binding_error", "native_job_id", "native_job_file", "native_job_start")


def _number(value: object) -> float | None:
    """A finite real number (bool is not one), else None."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        return None
    return float(value)


def _verified_spaghetti(e: Event, _now: float = 0.0) -> bool:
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


def _confident_detach(e: Event, _now: float = 0.0) -> bool:
    return e.data.get("confidence") != "low"


def _confirmed_filament_absent(e: Event, _now: float = 0.0) -> bool:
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


def _confirmed_review(event: Event, now: float) -> bool:
    from printer_ops.vision_review_contract import qualifies

    return qualifies(event, now=now)


# The one table of critical findings that can authorize a guarded pause.
QUALIFYING: Mapping[str, Callable[[Event, float], bool]] = {
    "filament": _confirmed_filament_absent,
    "vision_spaghetti": _verified_spaghetti,
    "vision_part_detached": _confident_detach,
    REVIEW_KIND: _confirmed_review,
}


def qualifying_event(
    events: list[Event], *, now: float, max_age_s: float = 600.0
) -> Event | None:
    """The newest event that justifies a pause, or None (module doc, INVARIANTS)."""
    if _number(now) is None or _number(max_age_s) is None or max_age_s < 0:
        return None
    candidates = [e for e in events if _qualifies(e, now, max_age_s)]
    return max(candidates, key=lambda e: e.ts, default=None)


def _qualifies(event: Event, now: float, max_age_s: float) -> bool:
    stamp = _number(event.ts)
    if stamp is None or not 0 <= now - stamp <= max_age_s:
        return False
    check = QUALIFYING.get(event.kind)
    return check is not None and event.severity == CRITICAL and check(event, now)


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
    _require_control(device, entry, controllable, own_full)
    return "critical-only"


def _require_control(device: Device, entry: FleetPrinter | None,
                     controllable: bool, own_full: bool) -> None:
    if controllable and (entry is None or own_full):
        return
    why = (
        f"owner {entry.owner}, access {entry.access}"
        if entry is not None and not own_full
        else f"adapter {device.adapter}, access {device.access}"
    )
    raise InvalidArgument(
        f"{device.name}.watch.pause_without_agent", "critical-only", ["off"],
        command="printer watch",
        extra=(
            f"{device.name} cannot be paused unattended ({why}): only our own fully controlled "
            "Moonraker printers can. Set pause_without_agent: off or remove the key."
        ),
    )


@dataclass(frozen=True)
class PauseResult:
    printer: str
    outcome: str  # paused | pause_unverified | failed | skipped
    detail: str  # one plain sentence: why / what happened (no secrets)
    job_id: str | None
    filename: str | None
    event: Event  # the qualifying event
    frame: str | None  # display frame, falling back to the first existing evidence frame
    webui: str | None = None  # http://HOST of the printer (Fluidd/Mainsail), for the resume hint
    action_status: str = "actual_or_unknown"  # known_unsent | actual_or_unknown | previous_claim
    retry_reason: str | None = None  # capture_binding/native_read only for a confirmed pre-call refusal
    job_start: float | None = None  # native clock; last successfully observed job, or unknown

    def to_event(self) -> Event:
        severity = (
            CRITICAL if self.outcome in ("failed", "pause_unverified") else WARNING
        )
        what = {
            "paused": "paused the print automatically",
            "pause_unverified": "asked the printer to pause but it did not confirm",
            "failed": "could NOT pause the print",
            "skipped": "did not pause the print",
        }[self.outcome]
        if self.event.kind == REVIEW_KIND and self.outcome == "paused":
            what = "paused the print after a verified camera review"
        return Event(
            self.printer,
            "auto_pause",
            severity,
            f"watcher {what}: {self.detail}",
            {
                "outcome": self.outcome,
                "action_status": self.action_status,
                "retry_reason": self.retry_reason,
                "detail": self.detail,
                "job_id": self.job_id,
                "filename": self.filename,
                "job_start": self.job_start,
                "trigger_kind": self.event.kind,
                "trigger_key": self.event.key
                or f"{self.event.printer}:{self.event.kind}",
                "frame": self.frame,
                **_review_links(self.event),
            },
            key=f"{self.printer}:auto_pause:{self.job_id or 'none'}",
            ts=self.event.ts,
        )

    def message(self) -> str:
        lines = [f"{self.printer}: {self.event.text}"]
        if self.outcome == "paused":
            actor = ("OMP confirmed a print failure; the watcher" if self.event.kind == REVIEW_KIND
                     else "The watcher")
            lines.append(
                f"{actor} PAUSED the print "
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

    display = event.data.get("frame")
    if isinstance(display, (str, os.PathLike)) and Path(str(display)).is_file():
        return str(display)
    return next((f for f in frames_of(event) if Path(f).is_file()), None)


def _utc(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _review_links(event: Event) -> dict[str, str]:
    if event.kind != REVIEW_KIND:
        return {}
    return {key: value for key in REVIEW_LINKS
            if isinstance(value := event.data.get(key), str) and value}


@dataclass(frozen=True)
class _Job:
    job_id: str
    filename: str
    start: float


@dataclass
class _Attempt:
    printer: str
    event: Event
    frame: str | None
    webui: str | None = None
    job: _Job | None = None
    action_status: str = "known_unsent"

    def result(self, outcome: str, detail: str, *, action_status: str | None = None,
               retry_reason: str | None = None) -> PauseResult:
        status = self.action_status if action_status is None else action_status
        return PauseResult(
            self.printer, outcome, detail,
            self.job.job_id if self.job else None,
            self.job.filename if self.job else None,
            self.event, self.frame, self.webui, status,
            retry_reason if status == "known_unsent" else None,
            self.job.start if self.job else None,
        )


@dataclass(frozen=True)
class _BindingProblem:
    detail: str
    retry_reason: str | None = None


@dataclass(frozen=True)
class _Claim:
    path: Path
    identity: os.stat_result
    payload: dict[str, Any]
    descriptor: int  # remains open until the attempt finishes, preventing inode reuse


def _owns_claim(claim: _Claim) -> bool:
    try:
        current = claim.path.lstat()
    except FileNotFoundError:
        return False
    return (current.st_dev, current.st_ino) == (claim.identity.st_dev, claim.identity.st_ino)


def _job_from_history(printer: str, status: PrinterStatus, record: JobRecord | None) -> _Job | None:
    if record is None or record.status != "in_progress":
        return None
    if (not isinstance(record.job_id, str) or not record.job_id
            or not isinstance(status.filename, str) or not status.filename
            or record.filename != status.filename
            or not _NAME.fullmatch(record.job_id) or not _NAME.fullmatch(printer)):
        return None
    start = _number(record.start_time)
    return _Job(record.job_id, record.filename, start) if start is not None else None


def _has_capture_protocol(event: Event) -> bool:
    return any(key in event.data for key in CAPTURE_FIELDS)


def _capture_job_problem(event: Event, job: _Job, now: float) -> str | None:
    from printer_ops.vision_capture_job import capture_binding_error

    try:
        captured = _number(event.data.get("frame_captured_at"))
        if captured is None or captured != event.ts:
            return "the camera capture timestamp does not match the alert"
        error = capture_binding_error(event.data, captured, now=now)
    except (TypeError, ValueError, KeyError, OverflowError):
        error = "the camera capture binding is malformed"
    if error is not None:
        return f"cannot bind the camera capture: {error}"[:240]
    identity = (event.data.get("native_job_id"), event.data.get("native_job_file"),
                event.data.get("native_job_start"))
    if identity != (job.job_id, job.filename, job.start):
        return "the camera capture belongs to a different native job"
    return None


def _expected_job_matches(event: Event, job: _Job) -> bool:
    if event.kind != REVIEW_KIND:
        return True
    expected_start = _number(event.data.get("expected_job_start"))
    return (event.data.get("expected_job_id") == job.job_id
            and event.data.get("expected_filename") == job.filename
            and expected_start is not None and expected_start == job.start)


def _native_read_retry_reason(exc: Exception) -> str | None:
    """Only typed communication failures can request fresh evidence before a new attempt."""
    permanent = (PermissionError, PrinterRefused, UnsupportedOperation)
    if isinstance(exc, permanent) or isinstance(exc.__cause__, permanent):
        return None
    if isinstance(exc, PrinterCommError):
        return "native_read"
    transient = {errno.EAGAIN, errno.EINTR, errno.EHOSTUNREACH, errno.ENETUNREACH,
                 errno.ENETDOWN, errno.ENETRESET, errno.ENOTCONN}
    if isinstance(exc, OSError) and (
        isinstance(exc, (TimeoutError, ConnectionError)) or exc.errno in transient
    ):
        return "native_read"
    return None


def _pause_outcome(paused: bool, acknowledged: bool, error: str | None, verify_s: float) -> tuple[str, str]:
    if paused:
        detail = (f"the printer reports paused (the pause request failed: {error})"
                  if error and not acknowledged else "the printer reports paused")
        return "paused", detail
    if acknowledged:
        return ("pause_unverified",
                f"the pause request was accepted but the printer was not paused after {verify_s:g} s")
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
        present = self._present_alerts(events)
        if not present:
            return
        from printer_ops.filament_episodes import record_verified_present
        from printer_ops.filament_sensors import current_presence

        try:
            recovery = self._filament_recovery(self._make_adapter())
            if recovery is None:
                return
            job, fresh = recovery
            for event in present:
                sensor = str(event.data["sensor"])
                if (event.data.get("file") == job.filename and event.ts >= job.start
                        and current_presence(fresh, sensor, detected=True)):
                    record_verified_present(
                        self.claim_dir or default_claim_dir(), self.printer, job.job_id, sensor,
                        filename=job.filename, job_start_time=job.start, observed_at=self.clock(),
                    )
        except Exception as exc:
            print(f"{self.printer}: filament recovery could not be verified: {exc}", file=sys.stderr)

    def _present_alerts(self, events: list[Event]) -> list[Event]:
        return [e for e in events if e.kind == "filament_present" and e.data.get("presence") is True
                and e.data.get("detected") is True and e.data.get("enabled") is True
                and isinstance(e.data.get("sensor"), str) and _number(e.ts) is not None
                and 0 <= self.clock() - e.ts <= self.max_event_age_s]

    def _filament_recovery(self, adapter: Adapter) -> tuple[_Job, dict[str, Any]] | None:
        status = adapter.status()
        fresh = adapter.filament_status()
        jobs = adapter.history(1)
        job = _job_from_history(self.printer, status, jobs[0] if jobs else None)
        stats = fresh.get("print_stats") if fresh is not None else None
        if (job is None or fresh is None or not isinstance(stats, dict)
                or stats.get("filename") != job.filename or stats.get("state") not in (PRINTING, PAUSED)):
            return None
        return job, fresh

    def pause(self, events: list[Event]) -> PauseResult | None:
        events = [item for item in events if item.printer == self.printer]
        self._record_filament_presence(events)
        event = qualifying_event(events, now=self.clock(), max_age_s=self.max_event_age_s)
        if event is None:
            return self._unqualified_review(events)
        attempt = _Attempt(self.printer, event, _first_frame(event))
        try:
            adapter = self._make_adapter()
        except Exception as exc:  # adapter boundary: report any failure without retrying
            return attempt.result("failed", f"cannot reach the printer: {str(exc)[:200]}")
        attempt.webui = f"http://{adapter.host}"
        job = self._read_job(adapter, attempt)
        if isinstance(job, PauseResult):
            return job
        attempt.job = job
        problem = self._binding_problem(event, job)
        if problem:
            return attempt.result("skipped", problem.detail, retry_reason=problem.retry_reason)
        claim = self._create_claim(attempt)
        if isinstance(claim, PauseResult):
            return claim
        try:
            return self._claimed_pause(adapter, attempt, claim)
        finally:
            os.close(claim.descriptor)

    def _unqualified_review(self, events: list[Event]) -> PauseResult | None:
        event = next((item for item in events if item.printer == self.printer
                      and item.kind == REVIEW_KIND and item.severity == CRITICAL), None)
        if event is None:
            return None
        return PauseResult(
            self.printer, "skipped", "the review evidence does not currently qualify for a pause",
            None, None, event, None, action_status="known_unsent",
        )

    def _claimed_pause(self, adapter: Adapter, attempt: _Attempt, claim: _Claim) -> PauseResult:
        refused = self._recheck_before_pause(adapter, attempt)
        if refused is not None:
            return self._release_unsent(attempt, claim, refused)
        try:
            owned = _owns_claim(claim)
        except OSError:
            owned = False
        if not owned:
            refused = attempt.result("skipped", "pause claim ownership changed; no PAUSE sent")
            return self._release_unsent(attempt, claim, refused)
        attempt.action_status = "actual_or_unknown"
        outcome, detail, acknowledged, error = self._request_pause(adapter)
        return self._finish(attempt, claim, outcome, detail, acknowledged, error)

    def _release_unsent(self, attempt: _Attempt, claim: _Claim, refused: PauseResult) -> PauseResult:
        """Only on a known pre-call refusal, with the original claim inode still pinned."""
        detail = refused.detail
        audit_dir = claim.path.parent / "refused"
        audit = audit_dir / f"{claim.path.stem}-{uuid.uuid4().hex}.json"
        final = {**claim.payload, "ts": self.clock(), "outcome": refused.outcome,
                 "detail": detail, "terminal": True, "pause_attempted": False,
                 "pause_acknowledged": False}
        try:
            audit_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            _write_result(audit, final)
            _sync_directory(audit_dir)
            _sync_directory(claim.path.parent)
            if _owns_claim(claim):
                claim.path.unlink()
                _sync_directory(claim.path.parent)
                detail += f"; unsent pause claim released; refusal saved at {audit}"
            else:
                attempt.action_status = "previous_claim"
                detail += f"; claim ownership changed, left untouched; refusal saved at {audit}"
        except (OSError, ValueError, TypeError) as exc:
            attempt.action_status = "previous_claim"
            detail += f"; unsent claim release unverified: {str(exc)[:160]}"
        return attempt.result(refused.outcome, detail, retry_reason=refused.retry_reason)

    def _read_job(self, adapter: Adapter, attempt: _Attempt) -> _Job | PauseResult:
        try:
            status = adapter.status()
        except Exception as exc:
            return attempt.result("failed", f"cannot read the printer state: {str(exc)[:200]}",
                                  retry_reason=_native_read_retry_reason(exc))
        if status.state != PRINTING:
            return attempt.result("skipped", f"the printer is {status.state}, not printing")
        if problem := self._filament_problem(adapter, attempt, status):
            return problem
        try:
            jobs = adapter.history(1)
        except Exception as exc:
            return attempt.result("failed", f"cannot read the job history: {str(exc)[:200]}",
                                  retry_reason=_native_read_retry_reason(exc))
        job = _job_from_history(self.printer, status, jobs[0] if jobs else None)
        if job is None:
            return attempt.result(
                "skipped", "cannot bind the current job to the printer's history, so pausing "
                "once per job cannot be guaranteed",
            )
        return job

    def _binding_problem(self, event: Event, job: _Job) -> _BindingProblem | None:
        if event.printer != self.printer:
            return _BindingProblem("the alert belongs to another printer")
        now = self.clock()
        if event.kind != REVIEW_KIND:
            if _has_capture_protocol(event):
                if problem := _capture_job_problem(event, job, now):
                    return _BindingProblem(problem, "capture_binding")
            elif event.ts < job.start:
                return _BindingProblem("the alert is older than the current job's start")
        if not _expected_job_matches(event, job):
            return _BindingProblem("the reviewed job does not match the printer's current job")
        if qualifying_event([event], now=now, max_age_s=self.max_event_age_s) is None:
            return _BindingProblem("the alert or its saved review evidence no longer qualifies for a pause")
        return None

    @staticmethod
    def _filament_problem(adapter: Adapter, attempt: _Attempt,
                          status: PrinterStatus) -> PauseResult | None:
        if attempt.event.kind != "filament":
            return None
        from printer_ops.filament_sensors import current_absence

        event = attempt.event
        if event.data.get("file") != status.filename:
            return attempt.result("skipped", "filament alert belongs to another file")
        try:
            fresh = adapter.filament_status()
        except Exception as exc:
            return attempt.result("failed", f"cannot recheck physical filament: {str(exc)[:200]}")
        stats = fresh.get("print_stats", {}) if fresh is not None else {}
        if (fresh is None or not isinstance(stats, dict) or stats.get("state") != PRINTING
                or stats.get("filename") != status.filename
                or not current_absence(fresh, str(event.data["sensor"]))):
            return attempt.result(
                "skipped", "physical absence is no longer confirmed on this job's active path",
            )
        return None

    def _claim_path(self, attempt: _Attempt) -> Path | PauseResult:
        assert attempt.job is not None
        job = attempt.job
        directory = self.claim_dir or default_claim_dir()
        if attempt.event.kind != "filament":
            return directory / f"{self.printer}-{job.job_id}.json"
        from printer_ops.filament_episodes import claim_path_for_absence

        try:
            return claim_path_for_absence(
                directory, self.printer, job.job_id, str(attempt.event.data["sensor"]),
                filename=job.filename, job_start_time=job.start, observed_at=self.clock(),
            )
        except (OSError, ValueError) as exc:
            return attempt.result("failed", f"cannot bind a filament episode, nothing was sent: {exc}")

    def _create_claim(self, attempt: _Attempt) -> _Claim | PauseResult:
        assert attempt.job is not None
        job = attempt.job
        claim_dir = self.claim_dir or default_claim_dir()
        claim_path = self._claim_path(attempt)
        if isinstance(claim_path, PauseResult):
            return claim_path
        payload: dict[str, Any] = {
            "printer": self.printer, "job_id": job.job_id, "filename": job.filename,
            "start_time": job.start, "ts": self.clock(), "outcome": "pause_requested",
            "terminal": False, "action": "pause", "authorized": True, "dry_run": False,
            "pid": os.getpid(), "policy_version": POLICY_VERSION, "source": SOURCE,
            "trigger_kind": attempt.event.kind, "frame": attempt.frame,
            "sensor": attempt.event.data.get("sensor") if attempt.event.kind == "filament" else None,
            **_review_links(attempt.event),
        }
        try:
            claim_dir.mkdir(parents=True, exist_ok=True)
            stream = claim_path.open("x")
        except FileExistsError:
            return attempt.result(
                "skipped", "a pause was already attempted for this job (by the watcher or "
                f"`printer guard`); see {claim_path}",
                action_status="previous_claim",
            )
        except OSError as exc:
            return attempt.result("failed", f"cannot create the pause claim, nothing was sent: {exc.strerror or exc}")
        descriptor: int | None = None
        try:
            with stream:
                identity = os.fstat(stream.fileno())
                json.dump(payload, stream, allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                descriptor = os.dup(stream.fileno())
            _sync_directory(claim_dir)
        except (OSError, ValueError, TypeError) as exc:
            if descriptor is not None:
                os.close(descriptor)
            return attempt.result("failed", f"cannot persist the pause claim, nothing was sent: {str(exc)[:200]}",
                                  action_status="previous_claim")
        assert descriptor is not None
        return _Claim(claim_path, identity, payload, descriptor)

    def _recheck_before_pause(self, adapter: Adapter, attempt: _Attempt) -> PauseResult | None:
        job = self._read_job(adapter, attempt)
        if isinstance(job, PauseResult):
            return job
        if job != attempt.job:
            return attempt.result("skipped", "the current job changed after the pause claim was created")
        problem = self._binding_problem(attempt.event, job)
        return (attempt.result("skipped", problem.detail, retry_reason=problem.retry_reason)
                if problem else None)

    def _request_pause(self, adapter: Adapter) -> tuple[str, str, bool, str | None]:
        acknowledged, error = False, None
        try:
            adapter.pause()
            acknowledged = True
        except Exception as exc:  # no retry; the once-per-job claim stays
            error = str(exc)[:200]
        paused, error = self._wait_for_pause(adapter, error)
        outcome, detail = _pause_outcome(paused, acknowledged, error, self.verify_s)
        return outcome, detail, acknowledged, error

    def _wait_for_pause(self, adapter: Adapter, error: str | None) -> tuple[bool, str | None]:
        deadline = self.clock() + self.verify_s
        paused = False
        while True:
            try:
                paused = adapter.status().state == PAUSED
            except Exception as exc:
                error = error or str(exc)[:200]
            if paused or self.clock() >= deadline:
                return paused, error
            self.sleep(POLL_S)

    def _finish(self, attempt: _Attempt, claim: _Claim, outcome: str, detail: str,
                acknowledged: bool, error: str | None) -> PauseResult:
        final = {**claim.payload, "ts": self.clock(), "outcome": outcome, "terminal": True,
                 "pause_attempted": True, "pause_acknowledged": acknowledged, "error": error}
        try:
            current = claim.path.lstat()
            if (current.st_dev, current.st_ino) == (claim.identity.st_dev, claim.identity.st_ino):
                _write_result(claim.path, final)
        except (OSError, ValueError, TypeError) as exc:
            detail += f"; the claim file could not be updated: {str(exc)[:200]}"
        detail = self._record_journal(attempt, outcome, claim.path, detail)
        return attempt.result(outcome, detail)

    def _record_journal(self, attempt: _Attempt, outcome: str, claim: Path, detail: str) -> str:
        assert attempt.job is not None
        try:
            links = _review_links(attempt.event)
            evidence = [links[key] for key in ("review_request", "review_result") if key in links]
            self._journal(outcome, attempt.job.job_id, attempt.job.filename, attempt.frame, claim, evidence)
        except Exception as exc:  # the pause stands; the journal is bookkeeping
            print(f"auto-pause: {self.printer}: settings journal write failed: {exc}", file=sys.stderr)
            detail += f"; the settings journal line could not be written: {str(exc)[:120]}"
        return detail

    def _journal(
        self, outcome: str, job_id: str, filename: str, frame: str | None, claim: Path,
        review_evidence: list[str] | None = None,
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
                "evidence": [x for x in (frame, str(claim), job_id) if x] + (review_evidence or []),
            },
        )
