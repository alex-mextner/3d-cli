from __future__ import annotations

from pathlib import Path
from typing import Any

from printer_ops.bed import BedConfig
from printer_ops.devices import Device, ResumeProfile
from printer_ops.vision import Frame

CFG = BedConfig(enabled=True, reference_park_xy=(5.0, 300.0))


def device() -> Device:
    resume = ResumeProfile("PURGE", 30, 0.5, 12, 5, 3, 1.75, 170, 10000, 275, ())
    return Device(
        "fixture",
        "moonraker",
        "127.0.0.1",
        1,
        "Snapmaker U1",
        Path("fixture.yaml"),
        access="full",
        resume=resume,
    )


class Printer:
    def __init__(self, state: str = "standby") -> None:
        self.state, self.z, self.homed = state, 70.0, "xyz"
        self.scripts: list[str] = []
        self.filename = "fixture.gcode"
        self.change_on_move = False

    def query(self, objects: str) -> dict[str, Any]:
        pos = [5.0, 300.0, self.z, 0.0]
        return {
            "webhooks": {"state": "ready"},
            "print_stats": {"state": self.state, "filename": self.filename},
            "toolhead": {
                "position": pos,
                "homed_axes": self.homed,
                "print_time": 10,
                "estimated_print_time": 20,
            },
            "gcode_move": {"gcode_position": pos},
            "idle_timeout": {"state": "Ready"},
            "motion_report": {
                "live_position": pos,
                "live_velocity": 0,
                "live_extruder_velocity": 0,
            },
            "virtual_sdcard": {
                "is_active": self.state == "printing",
                "file_position": 0,
            },
            "pause_resume": {"is_paused": self.state == "paused"},
        }

    def run_gcode(self, script: str, *, timeout: float = 120) -> None:
        self.scripts.append(script)
        for line in script.splitlines():
            if line.startswith("G1 Z"):
                self.z = float(line.split()[1][1:])
        if self.change_on_move:
            self.state = "printing"

    def file_metadata(self, filename: str) -> dict[str, Any]:
        return {}


class Camera:
    def __init__(
        self, printer: Printer, *, frozen: bool = False, fail: bool = False
    ) -> None:
        self.printer, self.frozen, self.fail, self.calls = printer, frozen, fail, 0
        self.race = False

    def keepalive(self) -> bool:
        return False

    def grab(self) -> Frame:
        if self.fail:
            raise OSError("fixture camera unavailable")
        self.calls += 1
        if self.race:
            self.printer.state = "printing"
        # Capture tests inject the pixel judgement; these bytes are not claimed to be real JPEGs.
        return Frame(
            200.0, b"frame" + str(0 if self.frozen else self.calls).encode(), 200.0
        )


class Light:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.on_calls = 0

    def __enter__(self) -> Light:
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def on(self) -> None:
        self.on_calls += 1

    def checked_report(self) -> dict[str, Any]:
        return {"verified_on": True, "on_for_frame": True}


def judge(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {
        "bed": "clear",
        "plate": "present",
        "reference_valid": True,
        "view_fraction": 0.98,
        "reason": "fixture",
    }
