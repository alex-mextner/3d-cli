"""Observe one bound native run and reconcile cancellation with terminal metadata."""
from __future__ import annotations

import signal
import time
from types import FrameType, TracebackType
from typing import Any

from test_ci_log import RunLog
from test_ci_provider import Provider, ProviderError
from test_ci_receipt import (
    ACTIVE, STATUSES, EvidenceError, object_value, positive,
    select_job, verify_receipt, verify_run,
)
from test_ci_store import GateError

POLL_SECONDS = 15
WAIT_SECONDS = 7200  # Native job: 90 minutes; allow up to 30 minutes for scheduling.
CANCEL_WAIT_SECONDS = 120


class Signals:
    """Signal handlers only record the first request; they never perform I/O."""

    def __init__(self) -> None:
        self.first: int | None = None
        self.previous: dict[int, Any] = {}

    def request(self, signum: int, _frame: FrameType | None) -> None:
        if self.first is None:
            self.first = signum

    def __enter__(self) -> Signals:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.previous[signum] = signal.signal(signum, self.request)
        return self

    def __exit__(self, _kind: type[BaseException] | None, _error: BaseException | None,
                 _trace: TracebackType | None) -> None:
        for signum, previous in self.previous.items():
            signal.signal(signum, previous)


class NativeRun:
    def __init__(self, provider: Provider, run_id: int, inputs: dict[str, str],
                 workflow_sha: str, log: RunLog, signals: Signals) -> None:
        self.provider, self.run_id, self.inputs = provider, run_id, inputs
        self.workflow_sha, self.log, self.signals = workflow_sha, log, signals
        self.deadline = time.monotonic() + WAIT_SECONDS
        self.cancel_deadline: float | None = None
        self.stop_code: int | None = None
        self.last_status: str | None = None
        self.result_failures = 0

    def read(self) -> dict[str, Any]:
        return verify_run(
            self.provider.request("run", str(self.run_id)),
            self.inputs, self.workflow_sha, self.run_id,
        )

    def confirm_terminal(self) -> None:
        """Authorize an explicit replacement only after fresh native stop evidence."""
        run = self.read()
        if run["status"] in ACTIVE or not self._stopped_jobs():
            raise GateError(f"Run {self.run_id} is still active; --retry requires a verified terminal run and jobs.")
        if self.read()["status"] != run["status"]:
            raise GateError(f"Run {self.run_id} changed while checking --retry; no replacement was requested.")

    def _reason(self) -> int | None:
        if self.signals.first is not None:
            return 128 + self.signals.first
        if self.log.failed:
            return 1
        return 124 if time.monotonic() >= self.deadline else None

    def _cancel(self) -> None:
        # Mark the attempt before the API call: an ambiguous response is not retried.
        self.cancel_deadline = time.monotonic() + CANCEL_WAIT_SECONDS
        self.log.record("cancel", f"Requesting cancellation of bound run {self.run_id}.")
        try:
            result = self.provider.request(
                "cancel", str(self.run_id), "--request-id", self.inputs["request_id"],
            )
            expected = {
                "cancel_requested": True, "run_id": self.run_id,
                "request_id": self.inputs["request_id"],
            }
            if result != expected:
                raise EvidenceError("Native cancellation acknowledgement does not match this request.")
            self.log.record("cancel", "Cancellation accepted; waiting for native terminal state.")
        except (ProviderError, EvidenceError) as exc:
            self.log.record("cancel", f"Cancellation outcome unknown: {exc}; reconciling native status.")

    def _stopped_jobs(self) -> bool:
        jobs = self.provider.request("jobs", str(self.run_id))
        if not isinstance(jobs, list):
            raise EvidenceError("Native cancellation jobs must be an array.")
        stopped = True
        for item in jobs:
            job = object_value(item, "Native cancellation job")
            positive(job.get("id"), "Native cancellation job ID")
            if job.get("run_id") != self.run_id or not isinstance(job.get("status"), str):
                raise EvidenceError("Native cancellation job has a different run identity.")
            if job["status"] not in STATUSES:
                raise EvidenceError("Native cancellation job has an unsupported status.")
            stopped = stopped and job["status"] not in ACTIVE
        return stopped

    def _terminal_stop(self, run: dict[str, Any]) -> int | None:
        try:
            if not self._stopped_jobs():
                return None
            fresh = self.read()
        except ProviderError as exc:
            self.log.record(
                "cancel", f"Terminal metadata temporarily unavailable: {exc}; keeping the original stop request and polling.",
            )
            return None
        if fresh["status"] != run["status"]:
            return None
        self.log.record("terminal", f"Native run {self.run_id} is {fresh['status']}; its jobs have stopped.")
        if fresh["status"] == "cancelled" and self.signals.first is None:
            self.log.record(
                "recovery", "The saved native run was cancelled; this is not a new local interrupt. "
                "To request a replacement for the selected index: dev run test -- --staged --retry",
            )
        return self.stop_code or 130

    def _result(self, run: dict[str, Any]) -> int:
        job = select_job(self.provider.request("jobs", str(self.run_id)), self.run_id)
        text = self.provider.logs(self.run_id, job["id"], job["attempt"], self.inputs["request_id"])
        self.log.output(text)
        code = verify_receipt(text, self.inputs, self.workflow_sha, self.run_id)
        fresh_run = self.read()
        fresh_job = select_job(self.provider.request("jobs", str(self.run_id)), self.run_id)
        if fresh_run["status"] != run["status"] or fresh_job != job:
            raise EvidenceError("Native result or job attempt changed during receipt verification.")
        if code == 0 and (run["status"] != "success" or job["status"] != "success"):
            raise EvidenceError("A receipt alone cannot override unsuccessful native run or job status.")
        if code and (run["status"] == "success" or job["status"] == "success"):
            raise EvidenceError("Native success contradicts the full-gate failure receipt.")
        self.log.record("result", f"Verified native run {self.run_id}, job {job['id']}, attempt {job['attempt']}, exit {code}.")
        return code

    def _retry_result(self, run: dict[str, Any]) -> int | None:
        try:
            return self._result(run)
        except ProviderError as exc:
            if reason := self._reason():
                self.stop_code = self.stop_code or reason
                return None
            self.result_failures += 1
            if self.result_failures > 2:
                self.log.record(
                    "result", "Terminal evidence is still unavailable after three attempts. "
                    "The request is retained; an explicit replacement uses: dev run test -- --staged --retry",
                )
                raise
            self.log.record(
                "result", f"Terminal evidence temporarily unavailable: {exc}; "
                f"retrying the same run ({self.result_failures}/2).",
            )
            return None

    def _observe(self) -> dict[str, Any] | None:
        try:
            return self.read()
        except ProviderError as exc:
            self.log.record("observe", f"Native run status temporarily unavailable: {exc}; keeping the request and polling.")
            return None

    def _step(self, run: dict[str, Any] | None) -> int | None:
        self.stop_code = self.stop_code or self._reason()
        if run is not None and run["status"] not in ACTIVE:
            if not self.stop_code and run["status"] != "cancelled":
                return self._retry_result(run)
            stopped = self._terminal_stop(run)
            if stopped is not None:
                return stopped
            self.stop_code = self.stop_code or 130
        if self.stop_code is not None and self.cancel_deadline is None:
            self._cancel()
        return None

    def wait(self) -> int:
        while True:
            run = self._observe()
            code = self._step(run)
            if code is not None:
                return code
            self._progress(run)
            time.sleep(POLL_SECONDS)

    def _progress(self, run: dict[str, Any] | None) -> None:
        if self.cancel_deadline is not None and time.monotonic() >= self.cancel_deadline:
            raise GateError(
                f"Run {self.run_id}: terminal cancellation remains unknown; request "
                f"{self.inputs['request_id']} is retained. The managed job timeout is not cancellation proof.",
                self.stop_code or 1,
            )
        status = run["status"] if run else "unavailable"
        if status != self.last_status:
            self.log.record("wait", f"Native run {self.run_id}: {status}.")
            self.last_status = status
