"""Private UTF-8 CI transcripts with progress and safe output-failure handling."""
from __future__ import annotations

import errno
import io
import os
import select
import sys
import tempfile
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO


WRITE_TIMEOUT = 5.0


def _write_fd(fd: int, data: bytes) -> None:
    previous = os.get_blocking(fd)
    deadline = time.monotonic() + WRITE_TIMEOUT
    remaining = memoryview(data)
    try:
        os.set_blocking(fd, False)
        poller = select.poll()
        poller.register(fd, select.POLLOUT)
        while remaining:
            available = deadline - time.monotonic()
            if available <= 0:
                raise TimeoutError(errno.ETIMEDOUT, "console consumer did not accept output before its deadline")
            try:
                written = os.write(fd, remaining)
            except (BlockingIOError, InterruptedError):
                poller.poll(max(1, int(min(0.1, available) * 1000)))
                continue
            if written <= 0:
                raise OSError(errno.EIO, "console output made no progress")
            remaining = remaining[written:]
    finally:
        os.set_blocking(fd, previous)


def _console_write(output: TextIO, text: str) -> None:
    encoding = getattr(output, "encoding", None) or "utf-8"
    data = text.encode(encoding, errors="backslashreplace")
    if isinstance(output, io.StringIO) or isinstance(getattr(output, "buffer", None), io.BytesIO):
        # In-memory embedding/capture has no blocking external consumer.
        output.write(data.decode(encoding))
        output.flush()
    else:
        _write_fd(output.fileno(), data)


def _silence(output: TextIO) -> None:
    # Buffered close or interpreter shutdown must not re-enter a blocked pipe.
    try:
        descriptor = output.fileno()
    except (OSError, ValueError, AttributeError):
        pass
    else:
        try:
            null = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(null, descriptor)
            finally:
                os.close(null)
        except OSError:
            with suppress(OSError):
                os.close(descriptor)
    with suppress(OSError, ValueError, AttributeError):
        output.close()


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
            _console_write(output, text)
        except (OSError, ValueError, AttributeError):
            # Encoding failures and closed streams raise ValueError, not OSError.
            self.failed = True
            self.closed_outputs.add(target)
            # Python retries standard-stream flushes at shutdown and otherwise
            # replaces the process status with 120 on a broken buffered pipe.
            setattr(sys, target, None)
            _silence(output)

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
