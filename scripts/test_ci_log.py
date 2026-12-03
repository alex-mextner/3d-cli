"""Private UTF-8 CI transcripts with progress and safe output-failure handling."""
from __future__ import annotations

import os
import sys
import tempfile
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO


class RunLog:
    """A failed output destination must not stop recording the CI transcript."""

    def __init__(self, file: TextIO, path: Path | None = None) -> None:
        self.file = file
        self.path = path
        self.failed = False
        self.file_failed = False
        self.closed_outputs: set[str] = set()

    @classmethod
    def create(cls, directory: Path = Path("/tmp")) -> RunLog:
        prefix = "test-ci-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=".log", dir=directory)
        try:
            return cls(os.fdopen(fd, "w", encoding="utf-8"), Path(name))
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            Path(name).unlink(missing_ok=True)
            raise

    def _console(self, text: str, target: str) -> None:
        if target in self.closed_outputs:
            return
        output = getattr(sys, target)
        try:
            encoding = getattr(output, "encoding", None)
            if encoding:
                text = text.encode(encoding, errors="backslashreplace").decode(encoding)
            print(text, file=output, end="", flush=True)
        except (OSError, ValueError):
            # Encoding failures and closed streams raise ValueError, not OSError.
            self.failed = True
            self.closed_outputs.add(target)
            # Python retries standard-stream flushes at shutdown and otherwise
            # replaces the process status with 120 on a broken buffered pipe.
            setattr(sys, target, None)
            with suppress(OSError, ValueError, AttributeError):
                output.close()

    def record(self, stage: str, message: str, *, console: bool = True) -> None:
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        entry = f"{stamp} [{stage}] {message}\n"
        if not self.file_failed:
            try:
                self.file.write(entry)
                self.file.flush()
            except (OSError, ValueError) as exc:
                self.failed = self.file_failed = True
                reason = exc.strerror if isinstance(exc, OSError) else type(exc).__name__
                self._console(f"Test log unavailable: {reason}; requesting CI cancellation.\n", "stderr")
        if console:
            self._console(entry, "stderr")

    def output(self, line: str) -> None:
        self.record("output", line.rstrip("\n"), console=False)
        self._console(line, "stdout")

    def close(self) -> None:
        try:
            self.file.close()
        except (OSError, ValueError) as exc:
            self.failed = self.file_failed = True
            reason = exc.strerror if isinstance(exc, OSError) else type(exc).__name__
            self._console(f"Test log unavailable while closing: {reason}; CI logging finished.\n", "stderr")
