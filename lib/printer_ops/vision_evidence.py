"""Private, durable camera evidence and raw-only replay selection."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import uuid4

if TYPE_CHECKING:
    from printer_ops.vision import Frame, FrameScore, VisionMonitor


def atomic_bytes(path: Path, data: bytes) -> None:
    fd, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _sync_directory(path: Path) -> None:
    # Reuse the guard's platform-aware directory durability primitive, not its actions.
    from printer_ops.guard import _sync_directory as sync

    sync(path)


def _private_directory(path: Path) -> None:
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for item in reversed(missing):
        try:
            item.mkdir(mode=0o700)
        except FileExistsError:
            if not item.is_dir():
                raise
        _sync_directory(item)
        _sync_directory(item.parent)


def save_pair(directory: Path, stem: str, raw: bytes, overlay: bytes) -> Path:
    _private_directory(directory)
    path = directory / f"{stem}-{uuid4().hex}.jpg"
    raw_path = path.with_suffix(".raw.jpg")
    try:
        atomic_bytes(path, overlay)
        atomic_bytes(raw_path, raw)
    except BaseException:
        for item in (path, raw_path):
            with contextlib.suppress(FileNotFoundError):
                item.unlink()
        raise
    return path


def _write_json(path: Path, value: Any) -> None:
    atomic_bytes(
        path, (json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n").encode()
    )


def _append_index(path: Path, row: dict[str, Any]) -> None:
    # Each monitor owns a UUID directory; no other process appends to this index.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "w") as output:
        output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        output.flush()
        os.fsync(output.fileno())
    _sync_directory(path.parent)


@dataclass
class EvidenceArchive:
    """One observation segment of one print; the UUID is not a native job ID.

    Only selected frames are retained, so this is an image replay set, not a claim
    that all earlier frames, baselines or the complete print were recorded.
    """

    root: Path
    printer: str
    started: float
    job_id: str = field(default_factory=lambda: uuid4().hex)
    _frames: dict[str, Path] = field(default_factory=dict)
    _failed: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _preceding_failure: dict[str, Any] | None = field(
        default=None, init=False, repr=False
    )

    @property
    def directory(self) -> Path:
        stamp = datetime.fromtimestamp(self.started, timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        printer = re.sub(r"[^A-Za-z0-9_.+-]", "_", self.printer)
        return self.root.expanduser().absolute() / f"{printer}-{stamp}-{self.job_id}"

    def save(
        self,
        raw: bytes,
        overlay: bytes,
        metadata: dict[str, Any],
    ) -> Path:
        if self._failed is not None:
            self.job_id = uuid4().hex
            self._frames.clear()
            self._preceding_failure, self._failed = self._failed, None
        try:
            return self._save(raw, overlay, metadata)
        except BaseException as exc:
            self._mark_failed(raw, metadata, exc)
            raise

    def _mark_failed(
        self, raw: bytes, metadata: dict[str, Any], error: BaseException
    ) -> None:
        try:
            captured = float(metadata.get("captured_at", math.nan))
        except (TypeError, ValueError, OverflowError):
            captured = math.nan
        self._failed = {
            "observed_job_id": self.job_id,
            "directory": self.directory.name,
            "error": type(error).__name__,
            "lost_capture": {
                "captured_at": captured if math.isfinite(captured) else None,
                "raw_sha256": hashlib.sha256(raw).hexdigest(),
                "restored": False,
            },
        }
        # The original error remains visible even if the disk cannot persist this marker.
        with contextlib.suppress(Exception):
            _private_directory(self.directory)
            _write_json(
                self.directory / "archive-status.json",
                {
                    **self._failed,
                    "status": "incomplete",
                    "sequence_complete": False,
                    "previous_incomplete_segment": self._preceding_failure,
                },
            )

    def _save(self, raw: bytes, overlay: bytes, metadata: dict[str, Any]) -> Path:
        digest = hashlib.sha256(raw).hexdigest()
        previous = self._frames.get(digest)
        if previous is not None:
            if not all(
                item.is_file()
                for item in (
                    previous,
                    previous.with_suffix(".raw.jpg"),
                    previous.with_suffix(".json"),
                )
            ):
                raise OSError("previously saved camera evidence is missing")
            self._observe_again(previous.with_suffix(".json"), metadata)
            return previous  # A duplicate cannot refresh the original acquisition time.
        path = save_pair(self.directory, digest, raw, overlay)
        raw_path, manifest = path.with_suffix(".raw.jpg"), path.with_suffix(".json")
        row = {
            **metadata,
            "evidence_version": 1,
            "printer": self.printer,
            "observed_job_id": self.job_id,
            "observed_started": self.started,
            "native_job_id": metadata.get("native_job_id"),
            "sequence_complete": False,
            "raw_sha256": digest,
            "annotated_sha256": hashlib.sha256(overlay).hexdigest(),
            "frame": raw_path.name,
            "annotated_frame": path.name,
            "manifest": manifest.name,
            "t": metadata["captured_at"],
            "review_status_at_capture": "unreviewed",
            "last_observed_at": metadata["captured_at"],
            "observation_count": 1,
        }
        if self._preceding_failure is not None:
            row["previous_incomplete_segment"] = self._preceding_failure
        try:
            _write_json(manifest, row)
            _append_index(self.directory / "meta.jsonl", row)
        except BaseException:
            for item in (path, raw_path, manifest):
                with contextlib.suppress(FileNotFoundError):
                    item.unlink()
            raise
        self._frames[digest] = path
        return path

    @staticmethod
    def _observe_again(manifest: Path, metadata: dict[str, Any]) -> None:
        record = json.loads(manifest.read_text())
        observed = metadata["captured_at"]
        if observed <= record["last_observed_at"]:
            return
        record.update(
            last_observed_at=observed,
            observation_count=record["observation_count"] + 1,
            last_observation=metadata,
        )
        _write_json(manifest, record)


def add_event(manifest: Path, event: dict[str, Any]) -> None:
    """Append an emitted event without changing the original capture facts."""
    record = json.loads(manifest.read_text())
    events = record.setdefault("events", [])
    if not any(item.get("key") == event.get("key") for item in events):
        events.append(event)
        _write_json(manifest, record)


def _invalid_replay(message: str) -> NoReturn:
    from errors import InvalidArgument

    raise InvalidArgument(
        "evidence",
        message,
        ["the unchanged original raw-frame archive"],
        command="printer vision eval",
        extra="Use the original saved raw frame and its unmodified meta.jsonl index.",
    )


def _indexed_rows(path: Path) -> list[dict[str, Any]] | None:
    index = path / "meta.jsonl"
    if not index.is_file():
        return None
    rows: list[dict[str, Any]] = []
    corrupt = False
    for line in index.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            corrupt = True
            continue
        if isinstance(row, dict):
            rows.append(row)
        else:
            corrupt = True
    is_archive = any(row.get("evidence_version") == 1 for row in rows)
    if not is_archive and not any(path.glob("*.raw.jpg")):
        return None  # Existing vision record folders keep their established loader.
    if corrupt or not rows or any(row.get("evidence_version") != 1 for row in rows):
        _invalid_replay(
            f"Saved camera evidence index is incomplete or invalid: {index}"
        )
    return rows


def _indexed_frame(directory: Path, row: dict[str, Any]) -> Path:
    name, digest = row.get("frame"), row.get("raw_sha256")
    if (
        not isinstance(name, str)
        or Path(name).name != name
        or not name.endswith(".raw.jpg")
        or not isinstance(digest, str)
    ):
        _invalid_replay("Saved camera evidence has an invalid raw-frame entry")
    frame = directory / str(name)
    if frame.is_symlink():
        _invalid_replay(f"Saved camera evidence path is a symlink: {frame}")
    try:
        actual = hashlib.sha256(frame.read_bytes()).hexdigest()
    except OSError as exc:
        _invalid_replay(f"Saved camera evidence is unreadable: {frame}: {exc}")
    if actual != digest:
        _invalid_replay(f"Saved camera frame hash does not match its capture: {frame}")
    return frame


def replay_paths(directory: Path) -> list[Path] | None:
    """Raw images in capture order, or None for legacy image/video selection.

    Readable legacy raw/overlay pairs select only their raw files. New archives
    additionally require the hashes in their index; overlays never enter eval.
    """
    if (directory / "archive-status.json").exists():
        _invalid_replay(f"Saved camera evidence segment is incomplete: {directory}")
    rows = _indexed_rows(directory)
    if rows is not None:
        return [_indexed_frame(directory, row) for row in rows]
    raw = sorted(directory.glob("*.raw.jpg"))
    return raw or None


def capture_metadata(
    monitor: VisionMonitor, frame: Frame, score: FrameScore | None
) -> dict[str, Any]:
    state, filename = monitor.job or (None, None)
    context = (
        monitor.context
        if monitor.context and monitor.context.filename == filename
        else None
    )
    return {
        **monitor.native_capture,
        "captured_at": frame.ts,
        "source_modified": frame.modified,
        "file": filename,
        "state": state,
        "progress": monitor.progress,
        "print_total_duration": monitor.print_duration,
        "filament_used": monitor.filament_used,
        "quality": score.quality if score else None,
        "early_layer_review": monitor._early_layer.evidence(),
        "context_available": context is not None,
        "z": context.z if context else None,
        "x": context.x if context else None,
        "y": context.y if context else None,
        "objects": context.objects if context else [],
        "score": None
        if score is None
        else {
            "p": score.p,
            "q": score.q,
            "luma": score.luma,
            "boxes": [asdict(box) for box in score.boxes],
            "probs": score.probs,
            "masked": score.masked,
            "findings": [
                {
                    "kind": item.kind,
                    "severity": item.severity,
                    "text": item.text,
                    "data": item.data,
                }
                for item in score.findings
            ],
        },
        "tracker": asdict(monitor.tracker),
        "raw_tracker": asdict(monitor.raw_tracker),
        "pipeline": monitor.evidence_pipeline,
        "selection": "monitor_warmup_or_raw_warning_floor_or_finding_or_camera_alarm",
    }


def pipeline_metadata(
    scorer: Any,
    config: dict[str, Any],
    camera: Any,
) -> dict[str, Any]:
    """Identity of the effective pixel pipeline, excluding camera URLs/credentials."""
    from vision_detect import LIB, OBICO
    from vision_verify import CLIP, PROMPTS

    sources = [
        "vision_detect.py",
        "vision_verify.py",
        "vision_geometry.py",
        "vision_detach.py",
        "vision_scene.py",
        "vision_quality.py",
        "vision_model.py",
        "printer_ops/vision.py",
        "printer_ops/vision_disagreement.py",
        "printer_ops/vision_capture_job.py",
        "printer_ops/vision_early_layer.py",
        "printer_ops/vision_protection.py",
    ]
    record: dict[str, Any] = {
        "detector": {"name": OBICO.name, "expected_sha256": OBICO.sha256},
        "verifier": (
            {
                "name": CLIP.name,
                "expected_sha256": CLIP.sha256,
                "prompts_sha256": hashlib.sha256(PROMPTS.read_bytes()).hexdigest(),
            }
            if scorer.verifier is not None
            else None
        ),
        "configuration": {
            key: config[key]
            for key in (
                "verify",
                "ignore",
                "geometry",
                "scene",
                "head",
                "detach",
                "fixed_bed",
                "model",
            )
            if key in config
        },
        "calibration": asdict(camera) if scorer.geometry is not None else None,
        "enabled": {
            "geometry": scorer.geometry is not None,
            "fixed_bed": scorer.fixed_bed is not None,
            "quality": scorer.quality is not None,
            "model": scorer.model is not None,
        },
        "source_sha256": {
            name: hashlib.sha256((LIB / name).read_bytes()).hexdigest()
            for name in sources
        },
    }
    if scorer.model is not None:
        from vision_model import HEAD_NAME, PROMPTS_FILE, TIER_B
        from vision_detect import models_dir

        head = models_dir() / HEAD_NAME
        record["model"] = {
            "name": TIER_B.name,
            "expected_sha256": TIER_B.sha256,
            "prompts_sha256": hashlib.sha256(PROMPTS_FILE.read_bytes()).hexdigest(),
            "head_file_sha256_at_start": (
                hashlib.sha256(head.read_bytes()).hexdigest()
                if head.is_file()
                else None
            ),
        }
    return record
