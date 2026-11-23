"""Keep the shared lifecycle stream alive; never inspect agent PIDs locally."""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from errors import ThreeDError
from printer_ops.agent_subscriptions import source_for


class SharedWatch:
    """One stream per configured printer, with reconnect only after failure."""

    def __init__(
        self,
        printer: str,
        command: str,
        on_message: Callable[[dict[str, Any]], None],
        on_connect: Callable[[], None],
        on_error: Callable[[str], None],
        *,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    ) -> None:
        self.printer, self.command = printer, command
        self.on_message, self.on_connect, self.on_error = (
            on_message,
            on_connect,
            on_error,
        )
        self.popen = popen
        self.stop = threading.Event()
        self.process: subprocess.Popen[str] | None = None
        self.thread = threading.Thread(
            target=self.run, name=f"printer-agent-watch-{printer}", daemon=True
        )

    def start(self) -> None:
        self.thread.start()

    def _stream(self) -> None:
        self.on_connect()
        process = self.popen(
            [self.command, "watch", "--source", source_for(self.printer)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.process = process
        try:
            if process.stdout is None:
                raise RuntimeError("shared watcher has no output stream")
            while not self.stop.is_set():
                line = process.stdout.readline(65537)
                if not line:
                    break
                if len(line) > 65536 or not line.endswith("\n"):
                    raise RuntimeError("shared watcher response exceeded its bound")
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise RuntimeError("shared watcher response is not an object")
                self.on_message(message)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            self.process = None

    def run(self) -> None:
        backoff = 5.0
        while not self.stop.is_set():
            try:
                self._stream()
            except (
                OSError,
                ValueError,
                RuntimeError,
                ThreeDError,
                subprocess.SubprocessError,
            ):
                self.on_error("The shared agent lifecycle stream is unavailable.")
            if self.stop.wait(backoff):
                return
            backoff = min(60.0, backoff * 2)

    def close(self, timeout: float) -> None:
        self.stop.set()
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
        self.thread.join(max(0.0, timeout))
