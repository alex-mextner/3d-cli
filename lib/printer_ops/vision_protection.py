"""Re-offer camera findings only after a factual, unsent guard or native-read failure."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any

from printer_ops.vision_capture_job import capture_binding_error
from printer_ops.watch import CRITICAL, Event

NativeJob = tuple[str, str, float]


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    return float(value) if math.isfinite(value) else None


def _identity(data: dict[str, Any], keys: tuple[str, str, str]) -> NativeJob | None:
    ident, filename, started = (data.get(key) for key in keys)
    start = _number(started)
    if (
        not isinstance(ident, str)
        or not ident
        or not isinstance(filename, str)
        or not filename
    ):
        return None
    return (ident, filename, start) if start is not None else None


def _capture_agrees(data: dict[str, Any], job: NativeJob) -> bool:
    keys = ("native_job_id", "native_job_file", "native_job_start")
    if any(data.get(key) is not None for key in keys) and _identity(data, keys) != job:
        return False
    binding = data.get("native_binding")
    if (
        not isinstance(binding, dict)
        or binding.get("method") != "native_history_before_after"
    ):
        return False
    for boundary in ("before", "after"):
        sample = binding.get(boundary)
        if sample is None:
            continue
        if (
            not isinstance(sample, dict)
            or _identity(sample, ("job_id", "filename", "start_time")) != job
        ):
            return False
    return True


def _read_retry_job(event: Event, receipt: dict[str, Any]) -> NativeJob | None:
    captured = _number(event.data.get("frame_captured_at"))
    if captured is None or captured != event.ts:
        return None
    if capture_binding_error(event.data, captured) is not None:
        return None
    expected = _identity(
        event.data, ("native_job_id", "native_job_file", "native_job_start")
    )
    actual_keys = ("job_id", "filename", "job_start")
    if (
        any(receipt.get(key) is not None for key in actual_keys)
        and _identity(receipt, actual_keys) != expected
    ):
        return None
    return expected  # Expected from the capture; unknown actual read results remain unknown.


def _retry_job(
    event: Event, receipt: object, known_job: NativeJob | None
) -> NativeJob | None:
    if not isinstance(receipt, dict) or event.severity != CRITICAL or not event.key:
        return None
    reason = receipt.get("retry_reason")
    if not isinstance(reason, str):
        return None
    outcome = {"capture_binding": "skipped", "native_read": "failed"}.get(reason)
    if outcome is None:
        return None
    expected = {
        "printer": event.printer,
        "trigger_key": event.key,
        "action_status": "known_unsent",
        "outcome": outcome,
    }
    if any(receipt.get(key) != value for key, value in expected.items()):
        return None
    job = (
        _read_retry_job(event, receipt)
        if reason == "native_read"
        else _identity(receipt, ("job_id", "filename", "job_start"))
    )
    if job is None or (known_job is not None and job != known_job):
        return None
    return job if _capture_agrees(event.data, job) else None


def _digest(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 64:
        return None
    return value if all(char in "0123456789abcdef" for char in value) else None


@dataclass
class CaptureRetry:
    """An in-memory retry is consumed before dispatch; missing or unknown receipts stop it."""

    origin_key: str
    last_key: str
    job: NativeJob
    after: float
    seen: set[str]
    number: int = 0
    armed: bool = True

    @classmethod
    def from_receipt(
        cls,
        event: Event,
        receipt: object,
        known_job: NativeJob | None,
        previous: CaptureRetry | None = None,
    ) -> CaptureRetry | None:
        job = _retry_job(event, receipt, known_job)
        digest, captured = _digest(event.data.get("raw_sha256")), _number(event.ts)
        if job is None or digest is None or captured is None or not event.key:
            return None
        if previous is not None and (
            previous.last_key != event.key or previous.job != job
        ):
            return None
        return cls(
            previous.origin_key if previous else event.key,
            event.key,
            job,
            captured,
            (previous.seen | {digest}) if previous else {digest},
            previous.number if previous else 0,
        )

    def take(
        self,
        native_capture: dict[str, Any],
        jpeg: bytes,
        captured_at: float,
        *,
        now: float,
        modified: float | None,
        max_age_s: float,
    ) -> bool:
        if not self.armed or not self._fresh(captured_at, now, modified, max_age_s):
            return False
        digest = hashlib.sha256(jpeg).hexdigest()
        if (
            digest in self.seen
            or capture_binding_error(native_capture, captured_at, now=now) is not None
        ):
            return False
        if (
            _identity(
                native_capture, ("native_job_id", "native_job_file", "native_job_start")
            )
            != self.job
        ):
            return False
        self.armed = False
        self.number += 1
        self.last_key = f"{self.origin_key}:retry:{self.number}"
        self.after = captured_at
        self.seen.add(digest)
        return True

    def _fresh(
        self, captured_at: float, now: float, modified: float | None, max_age_s: float
    ) -> bool:
        if not math.isfinite(captured_at) or not math.isfinite(now):
            return False
        if not self.after < captured_at or not 0 <= now - captured_at <= max_age_s:
            return False
        return modified is None or (
            math.isfinite(modified) and now - max_age_s <= modified <= now + 5.0
        )
