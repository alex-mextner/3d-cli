"""vision_lock.py — at most one live `3d printer vision NAME` per printer (#715).

WHAT: `acquire(printer)` takes a non-blocking exclusive flock on `<state dir>/vision/NAME.lock` and keeps the file
  open for the life of the process; it writes `pid` and the start time into the file so the loser can name the holder.

WHY: two live loops on one printer double the camera captures the printer pays for, double every alert and — before
  #715 — double the 1.2 GB of resident models. A hand-started `3d printer vision u1` next to the always-on unit was
  possible and silent.

LOCK SEMANTICS: flock belongs to the open file description, so the kernel releases it when the holder dies, `kill -9`
  included: there is never a stale lock to clean up. The one-shot `--once` look does not take it (it neither polls
  forever nor writes the status file).

INVARIANTS: stdlib only; the holder's pid is advice for the message, the flock is the truth.
"""

from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path
from typing import IO


class VisionAlreadyRunning(Exception):
    """Another live loop holds the printer's lock; `holder` is what its lock file says about it."""

    def __init__(self, printer: str, path: Path, holder: str) -> None:
        super().__init__(
            f"another `3d printer vision {printer}` is already running ({holder}; lock {path})"
        )
        self.printer, self.path, self.holder = printer, path, holder


def lock_path(printer: str) -> Path:
    from cli.paths import state_dir

    return state_dir() / "vision" / f"{printer}.lock"


def _holder(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text or "holder unknown"


def acquire(printer: str, path: Path | None = None) -> IO[str]:
    """The open lock file; keep a reference to it until the process ends. Raises VisionAlreadyRunning."""
    target = path or lock_path(printer)
    target.parent.mkdir(parents=True, exist_ok=True)
    fh = open(target, "a+", encoding="utf-8")  # noqa: SIM115 — the handle IS the lock, closed at process end
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = _holder(target)
        fh.close()
        raise VisionAlreadyRunning(printer, target, holder) from None
    fh.seek(0)
    fh.truncate()
    fh.write(f"pid {os.getpid()}, since {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    fh.flush()
    return fh
