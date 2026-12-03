"""Durable filament episodes; camera/whole-job claims are left untouched.

Callers verify the native job, file, active sensor and physical reading first.
A new absence episode requires fresh presence AFTER a verified-paused episode,
then a newer absence while that same job is printing. Pending, failed and
unverified sends never rearm. The returned claim is still created with open("x")
by AutoPauser, so concurrent callers cannot send the same episode twice.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_SCHEMA = 1


def _timestamp(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite timestamp")
    if value < 0:
        raise ValueError(f"{label} must not be negative")
    return float(value)


@dataclass(frozen=True)
class _Paths:
    root: Path
    prefix: str

    @property
    def state(self) -> Path:
        return self.root / f"{self.prefix}.state.json"

    @property
    def lock(self) -> Path:
        return self.root / f"{self.prefix}.lock"

    def claim(self, episode: int) -> Path:
        return self.root / f"{self.prefix}.episode-{episode:04d}.json"


def _context(
    claim_dir: Path, printer: str, job_id: str, sensor: str, *,
    filename: str, job_start_time: float, observed_at: float,
) -> tuple[_Paths, dict[str, Any], float]:
    if not _COMPONENT.fullmatch(printer) or not _COMPONENT.fullmatch(job_id):
        raise ValueError("invalid printer or native job identifier")
    if not sensor or not isinstance(sensor, str) or not filename or not isinstance(filename, str):
        raise ValueError("sensor and native filename must be nonempty strings")
    start = _timestamp(job_start_time, "job_start_time")
    observed = _timestamp(observed_at, "observed_at")
    if observed < start:
        raise ValueError("physical observation predates this native job")
    digest = hashlib.sha256(sensor.encode("utf-8")).hexdigest()
    paths = _Paths(Path(claim_dir), f"{printer}-{job_id}-filament-{digest}")
    identity = {"printer": printer, "job_id": job_id, "sensor": sensor,
                "filename": filename, "start_time": start}
    return paths, identity, observed


@contextmanager
def _locked(paths: _Paths) -> Iterator[None]:
    paths.root.mkdir(parents=True, exist_ok=True)
    fd = os.open(paths.lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_state(path: Path, state: dict[str, Any]) -> None:
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, allow_nan=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _load_state(
    paths: _Paths, identity: dict[str, Any], *, create: bool,
) -> dict[str, Any] | None:
    try:
        state = json.loads(paths.state.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not create:
            return None
        state = {"schema": _SCHEMA, **identity, "episode": 0, "recovery": None}
        _write_state(paths.state, state)
        return state
    if not isinstance(state, dict) or state.get("schema") != _SCHEMA:
        raise ValueError("unrecognized filament episode state; refusing to reset it")
    if any(state.get(key) != value for key, value in identity.items()):
        raise ValueError("filament episode state does not match the native job")
    episode = state.get("episode")
    if isinstance(episode, bool) or not isinstance(episode, int) or episode < 0:
        raise ValueError("invalid filament episode number")
    recovery = state.get("recovery")
    if recovery is not None:
        if not isinstance(recovery, dict) or not isinstance(recovery.get("claim_sha256"), str):
            raise ValueError("invalid filament recovery evidence")
        _timestamp(recovery.get("observed_at"), "recovery observed_at")
        _timestamp(recovery.get("paused_at"), "recovery paused_at")
    return state


def _verified_paused(
    path: Path, identity: dict[str, Any],
) -> tuple[float, str] | None:
    try:
        content = path.read_bytes()
        claim = json.loads(content)
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        # A claim may still be being written. It is not verified recovery evidence.
        return None
    if not isinstance(claim, dict):
        return None
    if any(claim.get(key) != value for key, value in identity.items()):
        return None
    if claim.get("trigger_kind") != "filament" or claim.get("terminal") is not True:
        return None
    if claim.get("outcome") != "paused":
        return None
    try:
        paused_at = _timestamp(claim.get("ts"), "paused claim timestamp")
    except ValueError:
        return None
    return paused_at, hashlib.sha256(content).hexdigest()


def record_verified_present(
    claim_dir: Path, printer: str, job_id: str, sensor: str, *,
    filename: str, job_start_time: float, observed_at: float,
) -> bool:
    """Record a fresh physical True after a verified pause; return whether armed.

    The caller must verify the same native job/file and relevant presence sensor,
    with the job paused or printing. Encoder motion is not physical presence.
    An initial True without a prior verified-paused episode never arms anything.
    """
    paths, identity, observed = _context(
        claim_dir, printer, job_id, sensor, filename=filename,
        job_start_time=job_start_time, observed_at=observed_at,
    )
    with _locked(paths):
        state = _load_state(paths, identity, create=False)
        if state is None:
            return False
        prior = _verified_paused(paths.claim(state["episode"]), identity)
        if prior is None:
            return False
        paused_at, digest = prior
        if observed <= paused_at:
            return False
        recovery = state["recovery"]
        if recovery is not None and observed <= recovery["observed_at"]:
            return False
        state["recovery"] = {"observed_at": observed, "paused_at": paused_at,
                             "claim_sha256": digest}
        _write_state(paths.state, state)
        return True


def claim_path_for_absence(
    claim_dir: Path, printer: str, job_id: str, sensor: str, *,
    filename: str, job_start_time: float, observed_at: float,
) -> Path:
    """Choose one claim for fresh physical False while the same job is printing.

    The caller still uses exclusive creation before sending PAUSE. A prior failed
    or unknown send keeps returning the old, already-existing claim. Only fresh
    True after a verified pause followed by newer False advances the episode.
    """
    paths, identity, observed = _context(
        claim_dir, printer, job_id, sensor, filename=filename,
        job_start_time=job_start_time, observed_at=observed_at,
    )
    with _locked(paths):
        state = _load_state(paths, identity, create=True)
        assert state is not None
        recovery = state["recovery"]
        if recovery is not None and observed > recovery["observed_at"]:
            prior = _verified_paused(paths.claim(state["episode"]), identity)
            if prior == (recovery["paused_at"], recovery["claim_sha256"]):
                state["episode"] += 1
                state["recovery"] = None
                _write_state(paths.state, state)
        return paths.claim(state["episode"])
