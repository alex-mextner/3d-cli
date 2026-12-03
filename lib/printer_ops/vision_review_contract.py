"""Read-only validation of durable camera-review decisions before guarded action."""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from printer_ops.watch import CRITICAL, Event
from printer_ops.vision_capture_job import capture_binding_error

MAX_AGE_S = 120.0
MAX_FILE_BYTES = 4 * 1024 * 1024
FAILURES = frozenset({"spaghetti", "detached_part", "printing_in_air", "nozzle_blob", "layer_shift"})
VERDICTS = frozenset({"CONFIRMED_FAILURE", "UNRESOLVED", "CLEAR"})


def number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("review metadata is missing, symlinked or too large")
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("review metadata must be a JSON object")
    return value


def write_json(path: Path, value: dict[str, Any]) -> None:
    """Atomic private metadata; sync both the file and its containing directory."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(value, output, ensure_ascii=False, allow_nan=False, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
        descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        Path(name).unlink(missing_ok=True)


def frame_hashes(frames: list[dict[str, Any]]) -> tuple[str, ...]:
    hashes = []
    for frame in frames:
        path = Path(frame["path"])
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("review image is missing, symlinked or too large")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != frame.get("sha256"):
            raise ValueError("review image differs from its saved capture")
        hashes.append(digest)
    return tuple(hashes)


def fresh_frames(frames: list[dict[str, Any]], *, now: float, job_start: float) -> bool:
    if not 2 <= len(frames) <= 3 or number(now) is None or number(job_start) is None:
        return False
    previous = -math.inf
    for frame in frames:
        captured = number(frame.get("captured_at"))
        if captured is None or not captured <= now or now - captured > MAX_AGE_S:
            return False
        if captured <= previous or frame.get("kind") != "raw":
            return False
        modified = number(frame.get("source_modified")) if frame.get("source_modified") is not None else None
        if frame.get("source_modified") is not None and (modified is None or not modified <= captured
                                                        or captured - modified > 30.0):
            return False
        previous = captured
    hashes = frame_hashes(frames)
    return len(set(hashes)) == len(hashes)


def _capture_bound(frame: dict[str, Any], now: float) -> bool:
    native = frame.get("native_job")
    if not isinstance(native, dict):
        return False
    data = {"native_job_id": native.get("job_id"), "native_job_file": native.get("filename"),
            "native_job_start": native.get("start_time"), "native_binding": frame.get("native_binding"),
            "native_binding_error": frame.get("native_binding_error")}
    return capture_binding_error(data, number(frame.get("captured_at")), now=now) is None


def captures_match_job(frames: list[dict[str, Any]], job: dict[str, Any], *, now: float) -> bool:
    """Native IDs bind the image; the before/after host times establish acquisition order."""
    return bool(frames) and all(frame.get("native_job") == job and frame.get("native_binding_error") is None
                                and _capture_bound(frame, now) for frame in frames)


def decision_for(text: str, request: dict[str, Any]) -> dict[str, Any]:
    """An exact, request-bound schema; arbitrary prose is an unresolved review."""
    decision = json.loads(text)
    required = {"request_id", "printer", "frame_sha256", "verdict", "failure_type", "reason"}
    if not isinstance(decision, dict) or set(decision) != required:
        raise ValueError("the model did not return the exact JSON decision schema")
    expected = [frame["sha256"] for frame in request["frames"]]
    if (decision.get("request_id") != request["request_id"] or decision.get("printer") != request["printer"]
            or decision.get("frame_sha256") != expected or decision.get("verdict") not in VERDICTS):
        raise ValueError("the model decision does not match this request and its images")
    reason = decision.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1600:
        raise ValueError("the model decision needs a bounded factual explanation")
    if decision["verdict"] == "CONFIRMED_FAILURE" and decision.get("failure_type") not in FAILURES:
        raise ValueError("confirmed visual failure has no supported failure type")
    if decision["verdict"] != "CONFIRMED_FAILURE" and decision.get("failure_type") is not None:
        raise ValueError("an unresolved or clear decision cannot assert a failure type")
    return decision


def _live_result(event: Event, request: dict[str, Any], result: dict[str, Any]) -> bool:
    return (request.get("schema") == 1 and request.get("mode") == "live" and result.get("schema") == 1
            and result.get("status") == "reviewed" and result.get("mode") == "live"
            and result.get("hardware_commands_sent") is False and event.data.get("review_mode") == "live"
            and event.data.get("review_verdict") in VERDICTS
            and event.data.get("review_verified_images") is True
            and result.get("dispatch_status") not in {"job_changed", "segment_changed", "shutdown", "interrupted", "delivery_failed"})


def _identity_matches(event: Event, request: dict[str, Any], result: dict[str, Any]) -> bool:
    if event.data.get("review_request_id") != request["request_id"] or result.get("request_id") != request["request_id"]:
        return False
    if event.printer != request["printer"] or result.get("printer") != request["printer"]:
        return False
    job = request["job"]
    if not isinstance(job, dict) or not all(isinstance(job.get(key), str) and job[key]
                                          for key in ("job_id", "filename")):
        return False
    expected = {"expected_job_id": job["job_id"], "expected_filename": job["filename"],
                "expected_job_start": job["start_time"]}
    return all(event.data.get(key) == value for key, value in expected.items())


def _bound_event(event: Event, request: dict[str, Any], result: dict[str, Any], now: float) -> bool:
    if not _live_result(event, request, result) or not _identity_matches(event, request, result):
        return False
    frames = request["frames"]
    if not captures_match_job(frames, request["job"], now=now):
        return False
    if not fresh_frames(frames, now=now, job_start=request["job"]["start_time"]):
        return False
    if event.ts != frames[-1]["captured_at"] or event.data.get("review_frame_sha256") != [f["sha256"] for f in frames]:
        return False
    created = number(request.get("created_at"))
    completed = number(result.get("completed_at"))
    return (created is not None and completed is not None and event.ts <= created <= completed <= now
            and event.data.get("review_completed_at") == completed)


def _native_matches(directory: Path, request: dict[str, Any], result: dict[str, Any], verdict: str) -> bool:
    from ai.omp_images import MAX_TRACE_BYTES, inspect_receipt

    trace = directory / "native-events.jsonl"
    if trace.is_symlink() or trace.stat().st_size > MAX_TRACE_BYTES:
        return False
    data = trace.read_bytes()
    if hashlib.sha256(data).hexdigest() != result.get("native_trace_sha256"):
        return False
    native = result.get("native", {})
    receipt = inspect_receipt(data.decode(), native.get("returncode", -1),
                              tuple(f["sha256"] for f in request["frames"]), request["model"])
    if not receipt.usable:
        return False
    decision = decision_for(receipt.text, request)
    return decision.get("verdict") == verdict and decision == result.get("decision")


def valid_review(event: Event, *, now: float) -> bool:
    """A current, bound visual assessment of any supported verdict; this is not action authority."""
    try:
        request_path, result_path = Path(event.data["review_request"]), Path(event.data["review_result"])
        if request_path.resolve().parent != result_path.resolve().parent:
            return False
        request, result = read_json(request_path), read_json(result_path)
        if hashlib.sha256(request_path.read_bytes()).hexdigest() != result.get("request_sha256"):
            return False
        return _bound_event(event, request, result, now) and _native_matches(
            result_path.parent, request, result, event.data["review_verdict"])
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def qualifies(event: Event, *, now: float) -> bool:
    """Only a critical confirmed live review may enter the separate guarded action route."""
    return (event.kind == "vision_review_confirmed" and event.severity == CRITICAL
            and event.data.get("review_verdict") == "CONFIRMED_FAILURE" and valid_review(event, now=now))
