from __future__ import annotations
from copy import deepcopy
import json
import re
import pytest
from printer_ops import inspection_motion as motion


class Printer:
    def __init__(self):
        self.scripts = []
        self.pos = [100.0, 100.0, 20.0, 0.0]
        self.original = list(self.pos)
        self.state = "paused"
        self.homed = "xyz"
        self.fail = False
        self.pending = 0

    def query(self, objects):
        return {
            "toolhead": {
                "position": list(self.pos),
                "homed_axes": self.homed,
                "axis_maximum": [220, 220, 250, 0],
                "extruder": "extruder",
            },
            "gcode_move": {
                "gcode_position": list(self.pos),
                "absolute_coordinates": False,
                "absolute_extrude": True,
                "speed_factor": 1.0,
                "extrude_factor": 1.0,
                "homing_origin": [0.0, 0.0, 0.0, 0.0],
            },
            "print_stats": {"state": self.state, "filename": "fixture.gcode"},
            "virtual_sdcard": {
                "file_position": 123,
                "is_active": self.state == "printing",
            },
            "pause_resume": {"is_paused": self.state == "paused"},
            "webhooks": {"state": "ready"},
            "save_variables": {"variables": {"vi_pending": self.pending}},
        }

    def run_gcode(self, script, **kwargs):
        self.scripts.append(script)
        if script.startswith("VI_BEGIN "):
            self.pending = 1
        elif script.startswith("VI_MOVE"):
            self.pos[2] = float(script.split("Z=")[1])
        elif script.startswith("VI_RETURN "):
            if self.fail:
                raise OSError("network lost")
            self.pos = list(self.original)
            self.pending = 0


def test_scan_restores_original_pose_and_does_not_resume(tmp_path):
    p = Printer()
    seen = []

    def capture(i, state):
        seen.append(deepcopy(state))
        return str(i)

    doc = motion.scan(
        p,
        [5.0, 15.0],
        tmp_path / "journal.json",
        capture,
        sleep=lambda _: None,
    )
    assert p.pos == p.original and doc["status"] == "restored" and len(seen) == 2
    assert [re.sub(r" TOKEN=\d+", "", text) for text in p.scripts] == [
        "VI_BEGIN",
        "VI_MOVE Z=25.000",
        "VI_MOVE Z=35.000",
        "VI_RETURN",
    ]


@pytest.mark.parametrize(
    "offsets", [[-1], [float("nan")], [float("inf")], [5, 300], [], [0], [5, 5]]
)
def test_bad_complete_plan_moves_nothing(tmp_path, offsets):
    p = Printer()
    with pytest.raises(ValueError):
        motion.scan(
            p, offsets, tmp_path / "j.json", lambda *a: "", sleep=lambda _: None
        )
    assert not p.scripts


def test_camera_exception_still_restores_and_preserves_journal(tmp_path):
    p = Printer()

    def broken(*a):
        raise OSError("camera")

    doc = motion.scan(p, [5], tmp_path / "j.json", broken, sleep=lambda _: None)
    assert doc["status"] == "restored" and doc["errors"] and p.pos == p.original


def test_failed_return_retains_durable_recovery_marker(tmp_path):
    p = Printer()
    p.fail = True
    doc = motion.scan(p, [5], tmp_path / "j.json", lambda *a: "", sleep=lambda _: None)
    assert doc["status"] == "recovery_required" and p.pending == 1
    assert (
        json.loads((tmp_path / "j.json").read_text())["status"] == "recovery_required"
    )


@pytest.mark.parametrize("state", ["printing", "error", "unknown"])
def test_active_or_unknown_state_cannot_begin_motion(tmp_path, state):
    p = Printer()
    p.state = state
    with pytest.raises(ValueError):
        motion.scan(p, [5], tmp_path / "j.json", lambda *a: "", sleep=lambda _: None)
    assert not p.scripts


def test_lost_homing_cannot_begin(tmp_path):
    p = Printer()
    p.homed = "xy"
    with pytest.raises(ValueError):
        motion.scan(p, [5], tmp_path / "j.json", lambda *a: "", sleep=lambda _: None)
    assert not p.scripts


def test_fractional_origin_at_max_offset_cannot_round_outside_firmware_bound():
    p = Printer()
    s = p.query("")
    s["gcode_move"]["gcode_position"][2] = 5.923624996302647
    target = motion.plan(s, [100.0])[0]
    wire = float(f"{target:.3f}")
    assert wire - s["gcode_move"]["gcode_position"][2] <= 100.0
