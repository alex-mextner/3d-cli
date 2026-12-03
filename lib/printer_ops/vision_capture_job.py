"""Read-only native job observations around a camera acquisition."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from printer_ops.base import PRINTING, Adapter, PrinterRefused, PrinterStatus


@dataclass(frozen=True)
class CaptureJob:
    job_id: str
    filename: str
    start_time: float
    checked_at: float

    @property
    def identity(self) -> tuple[str, str, float]:
        return self.job_id, self.filename, self.start_time


def status_number(status: PrinterStatus, key: str) -> float | None:
    stats = status.raw.get("print_stats")
    value = stats.get(key) if isinstance(stats, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def read_capture_job(
    adapter: Adapter, status: PrinterStatus, clock: Callable[[], float]
) -> CaptureJob:
    """Uses the adapter's normal bounded read timeout; never issues a hardware write."""
    records = adapter.history(1)
    record = records[0] if records else None
    if (
        status.state != PRINTING
        or not status.filename
        or record is None
        or record.status != "in_progress"
        or record.filename != status.filename
        or not record.job_id
        or record.start_time is None
        or not math.isfinite(record.start_time)
    ):
        raise PrinterRefused(
            "current native job is unavailable or does not match the printing status",
            command="printer vision",
        )
    return CaptureJob(record.job_id, record.filename, record.start_time, clock())


def binding_metadata(
    before: CaptureJob | None,
    after: CaptureJob | None,
    captured_at: float,
    error: str | None = None,
) -> dict[str, Any]:
    proof = {
        "method": "native_history_before_after",
        "captured_at": captured_at,
        "before": asdict(before) if before else None,
        "after": asdict(after) if after else None,
    }
    if error is None:
        error = _binding_error(before, after, captured_at)
    valid = before if error is None else None
    return {
        "native_job_id": valid.job_id if valid else None,
        "native_job_start": valid.start_time if valid else None,
        "native_job_file": valid.filename if valid else None,
        "native_binding": proof,
        "native_binding_error": error,
    }


def _binding_error(
    before: CaptureJob | None, after: CaptureJob | None, captured_at: float
) -> str | None:
    if before is None or after is None:
        return "native job was not observed both before and after the camera capture"
    if before.identity != after.identity:
        return "native job changed during the camera capture"
    times = (before.checked_at, captured_at, after.checked_at)
    if not all(math.isfinite(value) for value in times):
        return "camera/native observation time is not finite"
    if not before.checked_at <= captured_at <= after.checked_at:
        return "camera acquisition is outside the native job observations"
    return None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _proof_job(value: Any) -> CaptureJob | None:
    if not isinstance(value, Mapping):
        return None
    job_id, filename = value.get("job_id"), value.get("filename")
    start, checked = (
        _finite_number(value.get("start_time")),
        _finite_number(value.get("checked_at")),
    )
    if (
        not isinstance(job_id, str)
        or not job_id
        or not isinstance(filename, str)
        or not filename
    ):
        return None
    if start is None or checked is None:
        return None
    return CaptureJob(job_id, filename, start, checked)


def capture_binding_error(
    data: Mapping[str, Any],
    captured_at: float | None,
    *,
    now: float | None = None,
) -> str | None:
    """Shared pure admission check for an archived frame or an ordinary camera event.

    Callers still check current native identity, policy and evidence freshness before action.
    Missing protocol remains distinguishable by the caller for legacy non-camera events.
    """
    if "native_binding_error" not in data or data["native_binding_error"] is not None:
        return str(
            data.get("native_binding_error")
            or "capture has no successful native binding"
        )
    proof = data.get("native_binding")
    if (
        not isinstance(proof, Mapping)
        or proof.get("method") != "native_history_before_after"
    ):
        return "capture has no supported native before/after proof"
    before, after = _proof_job(proof.get("before")), _proof_job(proof.get("after"))
    capture = _finite_number(captured_at)
    if capture is None or _finite_number(proof.get("captured_at")) != capture:
        return "capture timestamp does not match the native observation proof"
    if error := _binding_error(before, after, capture):
        return error
    assert before is not None and after is not None
    if now is not None:
        current = _finite_number(now)
        if current is None or after.checked_at > current:
            return "native after observation is in the future of the action clock"
    identity = (
        data.get("native_job_id"),
        data.get("native_job_file"),
        _finite_number(data.get("native_job_start")),
    )
    if identity != before.identity:
        return "capture identity does not match the native observation proof"
    return None
