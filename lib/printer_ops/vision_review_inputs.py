"""Capture selection and immutable inputs for bounded visual reviews."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from errors import InvalidArgument
from printer_ops.base import PRINTING, Adapter
from printer_ops.vision_review_contract import MAX_AGE_S, captures_match_job, frame_hashes, fresh_frames, number, read_json, write_json

MAX_INDEX_BYTES = 16 * 1024 * 1024


def settings(value: object) -> dict[str, Any]:
    """Opt-in is explicit, with an explicit configured vision-capable model."""
    if value is None:
        return {"enabled": False}
    if not isinstance(value, dict) or set(value) - {"enabled", "model", "timeout_seconds"}:
        raise InvalidArgument("watch.vision.omp_review", str(value), ["enabled, model, timeout_seconds"],
                              command="printer vision")
    enabled = value.get("enabled", False)
    if not isinstance(enabled, bool):
        raise InvalidArgument("omp_review.enabled", str(enabled), ["true", "false"], command="printer vision")
    if not enabled:
        return {"enabled": False}
    model, timeout = value.get("model"), number(value.get("timeout_seconds", 60))
    if not isinstance(model, str) or "/" not in model or any(char.isspace() for char in model):
        raise InvalidArgument("omp_review.model", str(model), ["an explicit vision-capable provider/model"],
                              command="printer vision")
    if timeout is None or not 10 <= timeout <= 120:
        raise InvalidArgument("omp_review.timeout_seconds", str(timeout), ["10-120"], command="printer vision")
    return {"enabled": True, "model": model, "timeout_seconds": timeout}


def current_job(adapter: Adapter) -> dict[str, Any]:
    state = adapter.status()
    records = adapter.history(1)
    record = records[0] if records else None
    if (state.state != PRINTING or record is None or record.status != "in_progress"
            or not state.filename or record.filename != state.filename or not record.job_id
            or number(record.start_time) is None):
        raise ValueError("no active native job with matching status/history identity")
    return {"job_id": record.job_id, "filename": record.filename, "start_time": record.start_time}


def archive_rows(directory: Path) -> list[dict[str, Any]]:
    index = directory / "meta.jsonl"
    if index.is_symlink() or not index.is_file() or index.stat().st_size > MAX_INDEX_BYTES:
        raise ValueError("evidence index is missing, symlinked or larger than 16 MiB")
    rows = []
    for line in index.read_text().splitlines():
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("evidence_version") != 1:
            raise ValueError("evidence index has an invalid record")
        rows.append(row)
    return rows


def _row_frame(directory: Path, row: dict[str, Any]) -> dict[str, Any]:
    name = row.get("frame")
    if not isinstance(name, str) or Path(name).name != name or not name.endswith(".raw.jpg"):
        raise ValueError("evidence index must name an original raw JPEG in its directory")
    path = directory / name
    frame = {"path": str(path.absolute()), "sha256": row["raw_sha256"],
             "captured_at": row["captured_at"], "source_modified": row.get("source_modified"),
             "kind": "raw", "context": row,
             "native_job": {"job_id": row.get("native_job_id"), "filename": row.get("native_job_file"),
                            "start_time": row.get("native_job_start")},
             "native_binding_error": row.get("native_binding_error"), "native_binding": row.get("native_binding")}
    frame_hashes([frame])
    return frame


def select_live_frames(directory: Path, *, printer: str, job: dict[str, Any], now: float) -> list[dict[str, Any]]:
    rows = archive_rows(directory)
    matching = [row for row in rows if row.get("printer") == printer and row.get("file") == job["filename"]
                and row.get("state") == PRINTING and number(row.get("captured_at")) is not None
                and row["captured_at"] <= now
                and now - row["captured_at"] <= MAX_AGE_S
                and row.get("native_job_id") == job["job_id"] and row.get("native_job_file") == job["filename"]
                and row.get("native_job_start") == job["start_time"] and row.get("native_binding_error") is None]
    selected = matching[-3:]
    if not selected:
        raise ValueError("no fresh captures have a verified native identity for the current job")
    if len({row.get("observed_job_id") for row in selected}) != 1:
        raise ValueError("selected frames belong to different observation segments")
    frames = [_row_frame(directory, row) for row in selected]
    if not captures_match_job(frames, job, now=now) or not fresh_frames(frames, now=now, job_start=job["start_time"]):
        raise ValueError("need at least two distinct, fresh raw captures from the current native job")
    return frames


def select_historical_frames(source: Path) -> tuple[str, list[dict[str, Any]], str | None]:
    directory = source if source.is_dir() else source.parent
    rows = archive_rows(directory)
    if source.is_file() and source.name != "meta.jsonl":
        manifest = read_json(source)
        target = manifest.get("raw_sha256")
        stop = next((index for index, row in enumerate(rows) if row.get("raw_sha256") == target), None)
        if stop is None:
            raise ValueError("manifest is not indexed in its archive")
        rows = rows[:stop + 1]
    selected = rows[-3:]
    if not selected:
        raise ValueError("archive has no indexed captures")
    return str(selected[-1]["printer"]), [_row_frame(directory, row) for row in selected], selected[-1].get("file")


def create_request(directory: Path, *, printer: str, model: str, mode: str,
                   frames: list[dict[str, Any]], job: dict[str, Any] | None,
                   manifest: str | None = None, now: float | None = None,
                   additional_context: dict[str, Any] | None = None) -> Path:
    request_id = uuid4().hex
    destination = directory / request_id
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    copied = []
    for index, frame in enumerate(frames):
        original = Path(frame["path"])
        target = destination / f"frame-{index}.{frame['kind']}.jpg"
        with original.open("rb") as source, target.open("xb") as output:
            target.chmod(0o600)
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        if hashlib.sha256(target.read_bytes()).hexdigest() != frame["sha256"]:
            raise ValueError("capture changed while preparing immutable review input")
        copied.append({**frame, "path": str(target), "source_path": str(original)})
    request = {
        "schema": 1, "request_id": request_id, "printer": printer, "model": model,
        "mode": mode, "created_at": time.time() if now is None else now,
        "job": job, "frames": copied, "evidence_manifest": manifest,
        "additional_context": additional_context,
        "capture_context_note": "Monitor warmup is not a healthy label; p/q/trend are internal scores, not probabilities.",
    }
    path = destination / "request.json"
    write_json(path, request)
    return path
