#!/usr/bin/env python3
"""Run the project test gate on RunPod; keep all existing local commit hooks intact."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType
from typing import TextIO


ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = Path("/tmp")
APT_PACKAGES = (
    "openscad,xvfb,xauth,imagemagick,shellcheck,tesseract-ocr,"
    "tesseract-ocr-rus,mtools,xz-utils"
)


class RunLog:
    """A failed output destination must not stop draining the runner's pipe."""

    def __init__(self, file: TextIO) -> None:
        self.file = file
        self.failed = False
        self.file_failed = False
        self.closed_outputs: set[str] = set()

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
            # replaces the runner's status with 120 on a broken buffered pipe.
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
                self._console(f"Test log unavailable: {reason}; cancelling runner.\n", "stderr")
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
            self._console(f"Test log unavailable while closing: {reason}; runner finished.\n", "stderr")


class Cancellation:
    """Forward only the first parent cancellation; let the runner finish cleanup."""

    def __init__(self, log: RunLog) -> None:
        self.log = log
        self.pid: int | None = None
        self.requested: int | None = None
        self.sent = False
        self.reported = False

    def attach(self, pid: int) -> None:
        self.pid = pid
        self._forward()

    def request(self, signum: int, _frame: FrameType | None = None) -> None:
        if self.requested is not None:
            return
        self.requested = signum
        # This is a signal handler: never re-enter a buffered log/terminal write here.
        self._forward()

    def report(self) -> None:
        """Write the cancellation notice only from ordinary control flow."""
        if self.requested is None or self.reported:
            return
        self.reported = True
        self.log.record("interrupt", "Cancellation requested; waiting for runpod-run pod cleanup.")

    def _forward(self) -> None:
        if self.pid is None or self.requested is None or self.sent:
            return
        self.sent = True
        # It may already have exited; wait() below still collects its actual status.
        with suppress(ProcessLookupError):
            os.killpg(self.pid, self.requested)


@contextmanager
def _cancellation(log: RunLog) -> Iterator[Cancellation]:
    relay = Cancellation(log)
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        signals.append(signal.SIGHUP)
    previous = {signum: signal.signal(signum, relay.request) for signum in signals}
    try:
        yield relay
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _drain(process: subprocess.Popen[str], log: RunLog, cancel: Cancellation) -> int:
    assert process.stdout is not None
    try:
        for line in process.stdout:
            log.output(line)
            if log.failed:
                cancel.request(signal.SIGINT)
            cancel.report()
    except OSError as exc:
        log.failed = True
        log.record("error", f"Runner output unavailable: {exc.strerror}; waiting for cleanup.")
        cancel.request(signal.SIGINT)
        process.stdout.close()  # An unreadable pipe must not block its writer.
    return process.wait()


def _stream(command: list[str], log: RunLog) -> int:
    with _cancellation(log) as cancel, subprocess.Popen(
        command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
    ) as process:
        cancel.attach(process.pid)
        cancel.report()
        code = _drain(process, log, cancel)
        cancel.report()
    code = code if code >= 0 else 128 - code
    return code or int(log.failed)


def _launch(argv: list[str], log: RunLog) -> int:
    # runpod-run syncs a clean snapshot, so the staged diff needed by --fast is absent.
    # Run the stronger full gate instead of silently reducing coverage to smoke tests.
    arguments = [arg for arg in argv if arg != "--fast"]
    if not arguments:
        log.record("error", "Missing test-gate command; no remote job started.")
        return 2
    if "--fast" in argv:
        log.record("selection", "Using the full remote gate; snapshot has no staged diff.")
    if log.failed:
        return 2  # Do not allocate a pod if its execution cannot be logged.
    command = [
        "runpod-run", "--apt", APT_PACKAGES, "--timeout", "1800", "--", *arguments,
    ]
    try:
        return _stream(command, log)
    except OSError as exc:
        log.record("error", f"{type(exc).__name__}: {exc.strerror}; no local fallback.")
        return 127 if isinstance(exc, FileNotFoundError) else 126


def main(argv: list[str]) -> int:
    started = time.monotonic()
    prefix = "test-runpod-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
    try:
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=".log", dir=LOG_DIR)
    except OSError as exc:
        print(f"Cannot create private test log: {exc.strerror}; no job started.", file=sys.stderr)
        return 2
    log = RunLog(os.fdopen(fd, "w", encoding="utf-8"))
    try:
        log.record("start", f"RunPod test gate; log={name}")
        code = _launch(argv, log)
        elapsed = time.monotonic() - started
        log.record("complete", f"exit={code} elapsed={elapsed:.2f}s log={name}")
    finally:
        log.close()
    return code or int(log.failed)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
