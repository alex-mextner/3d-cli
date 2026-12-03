"""Atomic, collision-free camera evidence for emitted vision events."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from uuid import uuid4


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
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def save_pair(directory: Path, stem: str, raw: bytes, overlay: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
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
