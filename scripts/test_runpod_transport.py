"""Bounded native RunPod invocation and scoped teardown using its documented CLI."""
from __future__ import annotations

import codecs
import contextlib
import os
import re
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any

from test_ci_log import RunLog
from test_runpod_source import clean_environment

MAX_CAPTURE = 1024 * 1024
CANCEL_GRACE = 30.0


class Signals:
    def __init__(self) -> None:
        self.first: int | None = None
        self.previous: dict[int, Any] = {}

    def request(self, signum: int, _frame: FrameType | None) -> None:
        if self.first is None:
            self.first = signum

    def __enter__(self) -> Signals:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.previous[signum] = signal.signal(signum, self.request)
        return self

    def __exit__(self, _kind: type[BaseException] | None, _error: BaseException | None,
                 _trace: TracebackType | None) -> None:
        for signum, handler in self.previous.items():
            signal.signal(signum, handler)


def _signal_group(process: subprocess.Popen[bytes], signum: int) -> None:
    # No poll/reap before signalling: the unreaped leader pins this group's identity.
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signum)


def _reason(signals: Signals | None, log: RunLog, deadline: float, abort_on_log_failure: bool) -> int | None:
    if signals is not None and signals.first is not None:
        return 128 + signals.first
    if abort_on_log_failure and log.failed:
        return 1
    return 124 if time.monotonic() >= deadline else None


@dataclass
class _Drain:
    deadline: float
    abort_on_log_failure: bool
    stop_code: int | None = None
    stop_at: float | None = None

    def tick(self, process: subprocess.Popen[bytes], log: RunLog, signals: Signals | None) -> None:
        if self.stop_code is None:
            self.stop_code = _reason(signals, log, self.deadline, self.abort_on_log_failure)
            if self.stop_code is not None:
                self.stop_at = time.monotonic()
                _signal_group(process, signal.SIGTERM)
                log.record("cancel", f"Stopping the owned native process (exit {self.stop_code}).")
        if self.stop_at is None:
            return
        elapsed = time.monotonic() - self.stop_at
        if elapsed >= CANCEL_GRACE:
            _signal_group(process, signal.SIGKILL)
        if elapsed >= CANCEL_GRACE + 5:
            raise RuntimeError("Native output did not close after cancellation; termination is unverified.")


def _read_output(process: subprocess.Popen[bytes], log: RunLog, signals: Signals | None,
                 deadline: float, abort_on_log_failure: bool) -> tuple[int | None, str]:
    assert process.stdout is not None
    descriptor = process.stdout.fileno()
    os.set_blocking(descriptor, False)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    output = ""
    drain = _Drain(deadline, abort_on_log_failure)
    with selectors.DefaultSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        while True:
            drain.tick(process, log, signals)
            if not selector.select(0.2):
                continue
            try:
                chunk = os.read(descriptor, 65536)
            except (BlockingIOError, InterruptedError):
                continue
            text = decoder.decode(chunk, final=not chunk)
            if text:
                output = (output + text)[-MAX_CAPTURE:]
                log.output(text)
            if not chunk:
                return drain.stop_code, output


def run_native(command: list[str], *, cwd: Path, log: RunLog, timeout: float,
               signals: Signals | None = None, abort_on_log_failure: bool = True) -> tuple[int, str]:
    process = subprocess.Popen(
        command, cwd=cwd, env=clean_environment(), stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True,
    )
    try:
        stop_code, output = _read_output(process, log, signals, time.monotonic() + timeout, abort_on_log_failure)
        code = process.wait(timeout=5)
        native_code = 128 - code if code < 0 else code
        return stop_code if stop_code is not None else native_code, output
    finally:
        try:
            _signal_group(process, signal.SIGKILL)
            process.wait(timeout=5)
        finally:
            if process.stdout is not None:
                process.stdout.close()


def short_command(command: list[str], *, cwd: Path, log: RunLog) -> tuple[int, str]:
    return run_native(command, cwd=cwd, log=log, timeout=420, abort_on_log_failure=False)


def stop_owned_pod(runner: Path, name: str, cwd: Path, log: RunLog) -> bool:
    """A successful test is insufficient until native cleanup verifies this pod absent."""
    log.record("cleanup", f"Reconciling only owned pod name {name}.")
    try:
        stop_code, _ = short_command([str(runner), "--stop", name], cwd=cwd, log=log)
        status_code, status = short_command([str(runner), "--status"], cwd=cwd, log=log)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        log.record("cleanup", f"Pod termination is unverified: {type(exc).__name__}; retain name {name}.")
        return False
    present = any(name in line.split() for line in status.splitlines())
    recognized = re.search(r"(?m)^account total: .+ across \d+ pod\(s\)\s*$", status) is not None
    confirmed = stop_code == 0 and status_code == 0 and recognized and not present
    log.record("cleanup", f"Owned pod {name}: {'absent' if confirmed else 'termination unverified'}.")
    return confirmed
