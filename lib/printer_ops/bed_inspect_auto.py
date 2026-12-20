"""Bounded stationary evidence collection on a native dirty-bed alarm.

Normal alerts are never delayed or acknowledged by this sink. The child may only read
state/camera and use the chamber light; no axes, references, resume or cancel commands.
A report remains diagnostic UNKNOWN, including when the owner resumes during capture.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from printer_ops.devices import Device
from printer_ops.watch import Event
from printer_ops.watch_sinks import Sink

CAPTURE_TIMEOUT_S = 90


def is_dirty_pause_event(event: Event) -> bool:
    if not event.data.get("file"):
        return False
    if event.kind == "exception":
        exc = event.data.get("exception") or {}
        return isinstance(exc, dict) and exc.get("id") == 532 and exc.get("code") == 1
    if event.kind not in ("state", "snapshot") or event.data.get("state") != "paused":
        return False
    return (
        "detected dirty bed"
        in str(event.data.get("reason") or event.data.get("message") or "").lower()
    )


def inspector_argv(printer: str, args: list[str]) -> list[str]:
    from cli.pyrun import tool_argv
    from printer_ops.bed import BED_DEPS

    return tool_argv(BED_DEPS + ",pillow", "bed_inspect.py", [printer, *args])


def _read_result(out: Path, returncode: int) -> dict[str, Any]:
    report = out / "capture" / "report.json"
    result: dict[str, Any] = {
        "bed": "unknown",
        "automatic_action": "none",
        "frames": 0,
        "report": str(report),
        "error": None,
    }
    if returncode not in (0, 1) or not report.is_file():
        result["error"] = (
            f"inspection refused or failed (exit {returncode}); see capture.log"
        )
        return result
    doc = json.loads(report.read_text())
    result["frames"] = len(doc.get("observations") or [])
    result["frame"] = doc.get("contact_sheet")
    result["errors"] = doc.get("errors", [])
    if not doc.get("capture_complete") or result["frames"] < 3:
        result["error"] = "incomplete diagnostic series; no clearance"
    return result


def capture_pause(
    device: Device,
    event: Event,
    out: Path,
    *,
    runner: Callable[..., Any] = subprocess.run,
    argv_factory: Callable[[str, list[str]], list[str]] = inspector_argv,
) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    with (out / "trigger.json").open("x") as fh:
        json.dump(event.to_json(), fh, ensure_ascii=False, indent=2)
    args = [
        "--frames",
        "3",
        "--out",
        str(out / "capture"),
        "--json",
        "--paused-file",
        str(event.data["file"]),
    ]
    try:
        argv = argv_factory(device.name, args)
        with (out / "capture.log").open("w") as log:
            completed = runner(
                argv,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=CAPTURE_TIMEOUT_S,
                check=False,
            )
        result = _read_result(out, completed.returncode)
    except Exception as exc:  # failure must become evidence, not a dropped native alarm
        result = {
            "bed": "unknown",
            "automatic_action": "none",
            "frames": 0,
            "error": f"{type(exc).__name__}: {exc}",
            "report": str(out / "capture" / "report.json"),
        }
    (out / "capture-result.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


class PauseInspectionSink(Sink):
    name = "bed-inspection"

    def __init__(
        self,
        device: Device,
        emit: Callable[[Event], None],
        *,
        root: Path | None = None,
        capture: Callable[..., dict[str, Any]] = capture_pause,
    ) -> None:
        super().__init__()
        from printer_ops.bed import evidence_dir

        self.device, self.emit, self.capture = device, emit, capture
        self.root = (
            root if root is not None else evidence_dir() / "automatic" / device.name
        )
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._seen: str | None = None

    @property
    def ident(self) -> str:
        return f"{self.name}:{self.device.name}"

    def deliver(self, events: list[Event], suppressed: int = 0) -> list[Event]:
        for event in events:
            if event.printer != self.device.name:
                continue
            with self._lock:
                self._consider(event)
        return []  # evidence is not an alert receipt; the ordinary sinks still notify the owner

    def _consider(self, event: Event) -> None:
        if event.kind in ("state", "snapshot") and event.data.get("state") in (
            "printing",
            "idle",
            "complete",
            "cancelled",
        ):
            self._seen = None
        if not is_dirty_pause_event(event):
            return
        filename = str(event.data["file"])
        if self._seen == filename or (
            self._thread is not None and self._thread.is_alive()
        ):
            return
        self._seen = filename
        self._thread = threading.Thread(
            target=self._capture,
            args=(event,),
            daemon=True,
            name=f"bed-inspection-{self.device.name}",
        )
        self._thread.start()

    def _capture(self, event: Event) -> None:
        out = self.root / str(time.time_ns())
        try:
            result = self.capture(self.device, event, out)
        except Exception as exc:
            result = {
                "bed": "unknown",
                "automatic_action": "none",
                "frames": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if result.get("error"):
            self.stats.failed += 1
            self.stats.last_error = str(result["error"])
        text = (
            f"{self.device.name}: dirty-bed diagnostic series: {result.get('frames', 0)} frames; "
            "not an empty-bed confirmation; no motion, resume or cancel"
        )
        self.emit(
            Event(
                self.device.name,
                "bed_inspection",
                "warning",
                text,
                {
                    **result,
                    "file": event.data["file"],
                    "trigger": event.to_json(),
                    "evidence_dir": str(out),
                },
                key=f"{self.ident}:{out.name}",
            )
        )

    def close(self, timeout: float) -> None:
        if self._thread is not None:
            self._thread.join(max(0.0, timeout))


def attach_inspector(
    dispatcher: Any, device: Device, settings: dict[str, Any], *, dry_run: bool
) -> None:
    from printer_ops.bed import bed_config

    if (
        dry_run
        or device.access != "full"
        or device.adapter != "moonraker"
        or not bed_config(device).enabled
    ):
        return
    dispatcher.add(
        device.name,
        [PauseInspectionSink(device, dispatcher.submit)],
        settings["min_severity"],
        settings["dedup_s"],
    )
