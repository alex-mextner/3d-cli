"""Asynchronous, bounded OMP reviews of persistent camera incidents.

Only the live vision owner constructs this coordinator. It has no hardware-write
methods: a verified decision is submitted to the existing guarded dispatcher.
"""
from __future__ import annotations

import fcntl
import sys
import queue
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from cli.paths import state_dir
from printer_ops.base import PRINTING, Adapter
from printer_ops.vision_review_contract import MAX_AGE_S, number, read_json, valid_review, write_json
from printer_ops.vision_review_decision import Backend, perform_review, result_event
from printer_ops.vision_review_inputs import create_request, current_job, select_live_frames
from printer_ops.watch import WARNING, Event

RETRY_SECONDS = 60.0
MAX_ATTEMPTS = 3
REVIEW_KINDS = frozenset({"vision_detector_disagreement", "vision_spaghetti", "vision_part_detached",
                          "vision_model_spaghetti", "vision_model_part_detached", "vision_model_empty_bed",
                          "vision_early_layer_unverified"})
ACTION_ADMITTED = frozenset({"pending_guard", "submitted", "actual_or_unknown", "previous_claim", "unknown"})


def review_candidate(event: Event) -> bool:
    return (event.severity == WARNING and bool(event.data.get("replay_dir"))
            and (event.kind in REVIEW_KINDS or event.kind.startswith("quality_")))


def _action_blocks_retry(saved: dict[str, Any]) -> bool:
    admission = saved.get("action_submission")
    return (isinstance(admission, str) and admission in ACTION_ADMITTED) or (saved.get("verdict") == "CONFIRMED_FAILURE" and admission is None)


@contextmanager
def _claim(path: Path) -> Iterator[bool]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as lock:
        path.chmod(0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _saved(path: Path) -> dict[str, Any]:
    return read_json(path) if path.exists() else {}


def _abandon_pending(saved: dict[str, Any]) -> None:
    """Recover a released owner claim without overwriting terminal submission facts."""
    if saved.get("status") != "pending" or not saved.get("request"):
        return
    request_path = Path(saved["request"])
    result_path = request_path.parent / "result.json"
    result = _saved(result_path)
    terminal = result.get("dispatch_status") in {"submitted", "delivery_failed", "shutdown", "job_changed", "segment_changed"}
    if not terminal:
        admission = result.get("action_submission")
        result.update(dispatch_status="interrupted", recovered_at=time.time(),
                      action_submission="unknown" if admission in ACTION_ADMITTED else "not_submitted")
        if result.get("status") != "reviewed":
            if result.get("completed_at") is None:
                saved["retry_after"] = saved.get("native_deadline", saved.get("attempted_at", 0) + 125.0)
            result.update(status="interrupted", error="Previous live owner stopped before a complete receipt")
        write_json(result_path, result)
    saved.update(status=result.get("status", "interrupted"), action_submission=result.get("action_submission", "unknown"),
                 verdict=(result.get("decision") or {}).get("verdict", "UNRESOLVED"),
                 decision_current=result.get("decision_current", False), recovered_at=time.time())
    write_json(request_path.parent / "recovery.json", {"request": str(request_path), "at": saved["recovered_at"],
               "terminal_result_preserved": terminal, "action_submission": saved["action_submission"]})


class VisionReviewer:
    def __init__(self, printer: str, *, adapter_factory: Callable[[], Adapter],
                 deliver: Callable[[list[Event]], object], model: str,
                 backend: Backend | None = None, state_root: Path | None = None,
                 clock: Callable[[], float] = time.time, timeout: float = 60.0) -> None:
        from ai.backends import OmpBackend

        if not printer or Path(printer).name != printer:
            raise ValueError("review printer must be a simple configured name")
        self.printer, self.model = printer, model
        self.adapter_factory, self.deliver = adapter_factory, deliver
        self.backend = backend if backend is not None else OmpBackend(thinking="low")
        self.clock, self.timeout = clock, timeout
        self.root = state_root if state_root is not None else state_dir() / "vision-reviews"
        self.state_path = self.root / f"{printer}.json"
        self.lock_path = self.root / f"{printer}.lock"
        self._stop = threading.Event()
        self._admission = threading.Lock()
        self._resolutions: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._restored: queue.SimpleQueue[tuple[str, Event | None]] = queue.SimpleQueue()
        self._restore_checked = False
        self._observed_job_id: str | None = None
        self._thread: threading.Thread | None = None
        self._incident: Event | None = None
        self._filename: str | None = None
        self._next_attempt = 0.0
        self._pending_clear: tuple[float, str, bool] | None = None
        self._clear_started = False
        self._summary: dict[str, Any] = {}

    def status(self) -> dict[str, Any]:
        """A bounded in-memory snapshot; old-job decisions never describe a new job."""
        current = dict(self._summary)
        if (current.get("observed_job_id") != self._observed_job_id
                or current.get("filename") != self._filename):
            current = {}
        return {"enabled": True, "model": self.model, "state": "waiting",
                "verdict": None, "decision_current": False, **current}

    def observe(self, events: list[Event], *, state: str | None, filename: str | None,
                clear_at: float | None = None, clear_sha256: str | None = None,
                observed_job_id: str | None = None, replay_dir: Path | None = None,
                clear_material_verified: bool = False) -> None:
        """No adapter, filesystem scanning or model call runs in the camera cycle."""
        if state != PRINTING or filename != self._filename or observed_job_id != self._observed_job_id:
            self._incident = None
            self._filename = filename if state == PRINTING else None
            self._observed_job_id = observed_job_id
            self._pending_clear, self._clear_started = None, False
            self._restore_checked = False
            self._next_attempt = 0.0
        if state != PRINTING or self._stop.is_set():
            return
        self._apply_restoration()
        self._observe_incident(events, clear_at, clear_sha256, clear_material_verified)
        if self._thread is not None and self._thread.is_alive():
            return
        if self._pending_clear is not None:
            self._start(self._record_clear, self._pending_clear)
        elif self._incident is not None and self.clock() >= self._next_attempt:
            self._next_attempt = self.clock() + RETRY_SECONDS
            self._start(self.run_once, self._incident)
        elif replay_dir is not None and observed_job_id and not self._restore_checked and self.clock() >= self._next_attempt:
            self._next_attempt = self.clock() + RETRY_SECONDS
            self._start(self._restore_incident, (observed_job_id, Path(replay_dir)))

    def _observe_incident(self, events: list[Event], clear_at: float | None, clear_sha256: str | None,
                          material_verified: bool) -> None:
        early = self._incident is not None and self._incident.kind == "vision_early_layer_unverified"
        if clear_at is not None and clear_sha256 and not self._clear_started and (not early or material_verified):
            self._incident = None
            self._pending_clear = (clear_at, clear_sha256, material_verified)
            self._clear_started = True
        candidates = [event for event in events if review_candidate(event)]
        if candidates:
            self._incident = candidates[-1]
            self._clear_started = False
            self._restore_checked = True

    def _apply_restoration(self) -> None:
        while not self._restored.empty():
            segment, event = self._restored.get_nowait()
            if segment == self._observed_job_id:
                self._restore_checked = True
                if event is not None and self._incident is None:
                    self._incident, self._clear_started = event, False
                    self._next_attempt = 0.0

    def _recover_saved(self) -> dict[str, Any]:
        saved = _saved(self.state_path)
        if saved.get("status") == "pending":
            _abandon_pending(saved)
            write_json(self.state_path, saved)
        return saved

    @staticmethod
    def _previous_trigger(saved: dict[str, Any]) -> dict[str, Any]:
        if not saved.get("request"):
            return {}
        request = read_json(Path(saved["request"]))
        return (request.get("additional_context") or {}).get("trigger") or {}

    def _continuation(self, saved: dict[str, Any], job: dict[str, Any], segment: str, directory: Path) -> Event | None:
        clear = saved.get("clear") or {}
        cleared = clear.get("job") == job and clear.get("captured_at", 0) > saved.get("latest_captured_at", 0)
        if (_action_blocks_retry(saved) or cleared or
                (saved.get("verdict") == "CLEAR" and saved.get("decision_current")) or saved.get("job") != job):
            return None
        request = read_json(Path(saved["request"]))
        if request.get("mode") != "live" or request.get("printer") != self.printer or request.get("job") != job:
            return None
        trigger = (request.get("additional_context") or {}).get("trigger") or {}
        event = Event(self.printer, str(trigger.get("kind")), WARNING,
                      f"{self.printer}: continuing unresolved concern from previous observer: {str(trigger.get('text', ''))[:400]}",
                      {"replay_dir": str(directory), "observed_job_id": segment,
                       "review_resumed_from": saved["request"]},
                      key=f"{self.printer}:vision-review-resume:{saved.get('incident_id')}", ts=self.clock())
        return event if review_candidate(event) else None

    def _restore_incident(self, context: tuple[str, Path]) -> None:
        segment, directory = context
        try:
            with _claim(self.lock_path) as owned:
                if not owned or self._stop.is_set():
                    return
                saved = self._recover_saved()
                event = None
                if saved.get("printer") == self.printer and saved.get("request"):
                    event = self._continuation(saved, current_job(self.adapter_factory()), segment, directory)
                self._restored.put((segment, event))
        except Exception as exc:
            print(f"vision review {self.printer}: unresolved incident recovery deferred: {exc}",
                  file=sys.stderr, flush=True)

    def _start(self, target: Callable[..., None], argument: object) -> None:
        self._thread = threading.Thread(target=target, args=(argument,),
                                        name=f"vision-review-{self.printer}", daemon=True)
        self._thread.start()

    def _record_clear(self, capture: tuple[float, str, bool]) -> None:
        with _claim(self.lock_path) as owned:
            if not owned or self._stop.is_set():
                return
            try:
                job, saved = current_job(self.adapter_factory()), _saved(self.state_path)
                stamp, digest, material_verified = capture
                early = self._previous_trigger(saved).get("kind") == "vision_early_layer_unverified"
                if early and not material_verified:
                    self._pending_clear = None
                    return
                now = self.clock()
                valid = (number(stamp) is not None and stamp <= now
                         and now - stamp <= MAX_AGE_S and len(digest) == 64
                         and digest not in saved.get("frame_sha256", []))
                if valid and saved.get("job") == job and digest != (saved.get("clear") or {}).get("sha256"):
                    saved["clear"] = {"captured_at": stamp, "sha256": digest, "job": job}
                    write_json(self.state_path, saved)
                self._pending_clear = None
            except Exception:
                # A lost native identity cannot reset the budget. The next clear cycle can retry.
                self._clear_started = False
                self._pending_clear = None

    @staticmethod
    def _new_incident(saved: dict[str, Any], job: dict[str, Any], frames: list[dict[str, Any]]) -> bool:
        if saved.get("job") != job:
            return True
        clear = saved.get("clear") or {}
        return (clear.get("job") == job and clear.get("captured_at", 0) > saved.get("latest_captured_at", 0)
                and frames[-1]["captured_at"] > clear["captured_at"])

    def _eligible(self, saved: dict[str, Any], job: dict[str, Any],
                  frames: list[dict[str, Any]], now: float) -> bool:
        if saved.get("job") != job:
            return True
        if (_action_blocks_retry(saved) or now - saved.get("attempted_at", 0) < RETRY_SECONDS
                or now < saved.get("retry_after", 0)):
            return False
        if self._new_incident(saved, job, frames):
            return True
        return (saved.get("latest_sha256") != frames[-1]["sha256"] and saved.get("attempts", 0) < MAX_ATTEMPTS
                and not (saved.get("verdict") == "CLEAR" and saved.get("decision_current"))
                and not _action_blocks_retry(saved))

    def _exhausted(self, event: Event, saved: dict[str, Any]) -> None:
        if (saved.get("attempts", 0) < MAX_ATTEMPTS or saved.get("exhausted_notice")
                or (saved.get("verdict") == "CLEAR" and saved.get("decision_current")) or _action_blocks_retry(saved)):
            return
        saved.update(status="exhausted", review_outcome="UNRESOLVED", exhausted_notice=True)
        self._summary = {**self._summary, "state": "exhausted", "verdict": "UNRESOLVED"}
        write_json(self.state_path, saved)
        write_json(Path(saved["request"]).parent / "budget.json",
                   {"status": "exhausted", "verdict": "UNRESOLVED", "incident_id": saved["incident_id"],
                    "attempts": saved["attempts"], "at": self.clock()})
        if not self._stop.is_set():
            notice = replace(event, kind="vision_review_result", severity=WARNING,
                             text=f"{self.printer}: no actionable current visual decision; incident review budget exhausted",
                             data={**event.data, "review_status": "exhausted", "review_result": saved["result"],
                                   "review_state": str(self.state_path)})
            self.deliver([notice])

    def _after_clear(self, saved: dict[str, Any], job: dict[str, Any],
                     frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._new_incident(saved, job, frames) and (clear := saved.get("clear")):
            return [frame for frame in frames if frame["captured_at"] > clear["captured_at"]]
        return frames

    def _prepare(self, event: Event, saved: dict[str, Any]) -> tuple[Path, dict[str, Any]] | None:
        if self._observed_job_id is not None and event.data.get("observed_job_id") != self._observed_job_id:
            return None
        now = self.clock()
        job = current_job(self.adapter_factory())
        directory = Path(event.data["replay_dir"])
        frames = select_live_frames(directory, printer=self.printer, job=job, now=now)
        if not self._eligible(saved, job, frames, now):
            if not self._new_incident(saved, job, frames):
                self._exhausted(event, saved)
            return None
        frames = self._after_clear(saved, job, frames)
        if len(frames) < 2:
            return None
        request = create_request(directory / "reviews", printer=self.printer, model=self.model,
                                 mode="live", frames=frames, job=job,
                                 manifest=event.data.get("evidence_manifest"), now=now,
                                 additional_context={"trigger": {"kind": event.kind, "severity": event.severity,
                                                                 "text": event.text, "data": event.data}})
        new_incident = self._new_incident(saved, job, frames)
        state = {"schema": 1, "printer": self.printer, "status": "pending", "job": job,
                 "attempted_at": now, "native_deadline": now + self.timeout + 5.0,
                 "latest_sha256": frames[-1]["sha256"],
                 "latest_captured_at": frames[-1]["captured_at"], "frame_sha256": [f["sha256"] for f in frames],
                 "attempts": 1 if new_incident else 1 + saved.get("attempts", 0),
                 "incident_id": uuid4().hex if new_incident else saved["incident_id"], "clear": saved.get("clear"),
                 "request": str(request), "result": str(request.parent / "result.json")}
        write_json(self.state_path, state)
        self._summary = {"state": "pending", "verdict": None, "decision_current": False,
                         "filename": job["filename"], "observed_job_id": event.data.get("observed_job_id")}
        return request, state

    def _dispatch_status(self, request: Path, expected: dict[str, Any]) -> str:
        try:
            if current_job(self.adapter_factory()) != expected:
                return "job_changed"
        except Exception:
            return "job_changed"
        capture = read_json(request)["frames"][-1].get("context", {})
        if self._observed_job_id is not None and capture.get("observed_job_id") != self._observed_job_id:
            return "segment_changed"
        return "shutdown" if self._stop.is_set() else "ready"

    def _dispatch(self, request: Path, result: dict[str, Any], expected: dict[str, Any]) -> None:
        event = result_event(request, result)
        segment = read_json(request)["frames"][-1].get("context", {}).get("observed_job_id")
        status = self._dispatch_status(request, expected)
        current = status == "ready" and valid_review(event, now=self.clock())
        actionable = current and event.kind == "vision_review_confirmed"
        if status != "ready":
            event = replace(event, kind="vision_review_result", severity=WARNING,
                            data={**event.data, "review_dispatch_status": status})
        result.update(dispatch_status=status, decision_current=current, action_eligible=actionable,
                      action_submission="pending_guard" if actionable else "not_qualifying")
        write_json(request.parent / "result.json", result)
        # Close disarms admission during the fsync above. A delivery already inside this lock
        # may finish; close never interrupts an already-entered guarded hardware operation.
        with self._admission:
            if self._stop.is_set():
                result.update(dispatch_status="shutdown", decision_current=False, action_eligible=False, action_submission="not_submitted")
            else:
                self._deliver_review(event, result, status, actionable)
                verdict = (result.get("decision") or {}).get("verdict")
                resolved = verdict == "CLEAR" or (verdict == "CONFIRMED_FAILURE" and result.get("action_submission") != "known_unsent")
                if (current and resolved and isinstance(segment, str)
                        and self._observed_job_id == segment and not self._stop.is_set()
                        and valid_review(event, now=self.clock())):
                    self._resolutions.put(segment)
        write_json(request.parent / "result.json", result)

    def _deliver_review(self, event: Event, result: dict[str, Any], status: str, actionable: bool) -> None:
        try:
            delivered = self.deliver([event])
            result["dispatch_status"] = "submitted" if status == "ready" else status
            result["action_submission"] = self._guard_admission(event, result, delivered) if actionable else "not_qualifying"
        except Exception as exc:
            result.update(dispatch_status="delivery_failed", action_submission="unknown" if actionable else "not_qualifying",
                          dispatch_error=f"{type(exc).__name__}: {str(exc)[:400]}")

    @staticmethod
    def _guard_admission(event: Event, result: dict[str, Any], delivered: object) -> str:
        ident = event.data.get("review_request_id")
        receipt = delivered.get(ident) if isinstance(delivered, dict) else None
        if not isinstance(receipt, dict) or receipt.get("review_request_id") != ident or receipt.get("printer") != event.printer:
            return "unknown"
        admission = receipt.get("action_status")
        if not isinstance(admission, str) or admission not in {"known_unsent", "actual_or_unknown", "previous_claim"}:
            return "unknown"
        result["guard_receipt"] = receipt
        return str(admission)

    def _blocked(self, event: Event, exc: Exception) -> None:
        saved = _saved(self.state_path)
        receipt = Path(event.data["replay_dir"]) / "reviews" / f"blocked-{uuid4().hex}.json"
        diagnostic = {"schema": 1, "printer": self.printer, "status": "blocked", "verdict": "UNRESOLVED",
                      "at": self.clock(), "error": f"{type(exc).__name__}: {str(exc)[:400]}",
                      "evidence_manifest": event.data.get("evidence_manifest"),
                      "previous_request": saved.get("request")}
        write_json(receipt, diagnostic)
        self._summary = {"state": "blocked", "verdict": "UNRESOLVED", "decision_current": False,
                         "filename": self._filename, "observed_job_id": event.data.get("observed_job_id"),
                         "error": diagnostic["error"], "result": str(receipt)}
        # Keep the previous incident verdict/budget: a preparation failure is not a detector clear.
        saved.update(status="blocked", attempted_at=self.clock(), error=diagnostic["error"], blocked_receipt=str(receipt))
        write_json(self.state_path, saved)
        if not self._stop.is_set():
            notice = replace(event, kind="vision_review_result", severity=WARNING,
                             text=f"{self.printer}: visual review unresolved: {diagnostic['error']}",
                             data={**event.data, "review_status": "blocked", "review_state": str(self.state_path),
                                   "review_result": str(receipt)})
            self.deliver([notice])

    def _failed_attempt(self, event: Event, exc: Exception) -> None:
        try:
            self._blocked(event, exc)
        except Exception as storage_error:
            # Disk/notification failure must be visible without killing the independent camera loop.
            print(f"vision review {self.printer}: unresolved; receipt/notice failure: {storage_error}; original: {exc}",
                  file=sys.stderr, flush=True)

    def run_once(self, event: Event) -> None:
        """One claimed attempt; also a synchronous entry point for isolated contract tests."""
        if event.printer != self.printer:
            return
        try:
            with _claim(self.lock_path) as owned:
                if owned and not self._stop.is_set():
                    try:
                        self._run_claimed(event)
                    except Exception as exc:
                        self._failed_attempt(event, exc)
        except Exception as exc:
            print(f"vision review {self.printer}: unresolved; cannot acquire/persist owner claim: {exc}",
                  file=sys.stderr, flush=True)

    def _run_claimed(self, event: Event) -> None:
        saved = self._recover_saved()
        prepared = self._prepare(event, saved)
        if prepared is None:
            return
        request, state = prepared
        result = perform_review(request, self.backend, timeout=self.timeout, now=self.clock)
        self._dispatch(request, result, state["job"])
        state.update(status=result["status"], verdict=(result.get("decision") or {}).get("verdict", "UNRESOLVED"),
                     action_submission=result.get("action_submission"), action_eligible=result.get("action_eligible", False),
                     decision_current=result.get("decision_current", False))
        write_json(self.state_path, state)
        self._summary = {"state": result["status"], "verdict": state["verdict"],
                         "decision_current": state["decision_current"],
                         "filename": state["job"]["filename"],
                         "observed_job_id": event.data.get("observed_job_id"),
                         "result": str(request.parent / "result.json")}
        self._exhausted(event, state)

    def resolved_segments(self) -> list[str]:
        """The main camera loop applies resolutions; workers never mutate a monitor."""
        resolved = []
        while not self._resolutions.empty():
            resolved.append(self._resolutions.get_nowait())
        return resolved

    def close(self, timeout: float = 5.0) -> bool:
        """Disarm delivery immediately; retain native timeout and archive any in-flight verdict."""
        acquired = self._admission.acquire(blocking=False)
        self._stop.set()
        if acquired:
            self._admission.release()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(max(0.0, timeout))
        return self._thread is None or not self._thread.is_alive()


def build_reviewer(device: Any, dispatcher: Any, *, cfg: dict[str, Any], dry_run: bool) -> VisionReviewer | None:
    """Called only by the live loop, after the --once return; never by replay/eval."""
    from printer_ops import make_adapter
    from printer_ops.vision_review_inputs import settings

    configuration = settings(cfg.get("omp_review"))
    if dry_run or not configuration["enabled"]:
        return None
    return VisionReviewer(device.name, adapter_factory=lambda: make_adapter(device),
                          deliver=dispatcher.process_review, model=configuration["model"],
                          timeout=configuration["timeout_seconds"])
