from __future__ import annotations
import configparser
from pathlib import Path
from types import SimpleNamespace as NS
import pytest
import jinja2

ROOT = Path(__file__).resolve().parents[1]
CFG = ROOT / "assets/klipper/vision-inspection.cfg"


def context(**changes):
    state = {
        "active": 1,
        "token": 123,
        "fault": 0,
        "x": 110.0,
        "y": 110.0,
        "z": 20.0,
        "gz": 19.9,
        "ox": 0.0,
        "oy": 0.0,
        "oz": 0.0,
        "paused": 1,
        "filepos": 123,
        "job": "fixture.gcode",
        "tool": "extruder",
    }
    state.update(changes.pop("inspection", {}))
    p = {
        "toolhead": NS(
            homed_axes="xyz",
            position=NS(x=110.0, y=110.0, z=20.0),
            axis_maximum=NS(z=255.0),
            extruder="extruder",
        ),
        "gcode_move": NS(
            gcode_position=NS(z=19.9), homing_origin=NS(x=0.0, y=0.0, z=0.0)
        ),
        "print_stats": NS(state="paused", filename="fixture.gcode"),
        "virtual_sdcard": NS(file_position=123, is_active=False),
        "pause_resume": NS(is_paused=True),
        "save_variables": NS(variables={"vi_pending": 1}),
        "gcode_macro _VI_STATE": NS(**state),
    }
    p.update(changes)
    return p


def render(name, printer, **params):
    params.setdefault("TOKEN", 123)
    c = configparser.ConfigParser(interpolation=None)
    c.read(CFG)
    assert c.has_section("gcode_macro " + name), "inspection firmware is missing"
    env = jinja2.Environment(variable_start_string="{", variable_end_string="}")

    def fail(msg):
        raise ValueError(msg)

    return env.from_string(c["gcode_macro " + name]["gcode"]).render(
        printer=printer, params=params, action_raise_error=fail
    )


def test_scan_requires_firmware_resume_interlock_and_preserves_pause_state():
    p = context(inspection={"active": 0}, save_variables=NS(variables={}))
    script = render("VI_BEGIN", p)
    assert "SAVE_GCODE_STATE NAME=VISION_INSPECTION_STATE" in script
    assert (
        "PAUSE_STATE" not in script
        and "SAVE_VARIABLE VARIABLE=vi_pending VALUE=1" in script
    )


@pytest.mark.parametrize("z", [0, 19.8, 255, 999])
def test_firmware_refuses_lower_or_outside_z(z):
    with pytest.raises(ValueError):
        render("VI_MOVE", context(), Z=z)


@pytest.mark.parametrize(
    "changes",
    [
        {"inspection": {"active": 0}},
        {"inspection": {"fault": 1}},
        {"pause_resume": NS(is_paused=False)},
        {"print_stats": NS(state="printing", filename="fixture.gcode")},
        {"print_stats": NS(state="paused", filename="other.gcode")},
        {"virtual_sdcard": NS(file_position=124, is_active=False)},
        {
            "toolhead": NS(
                homed_axes="xy",
                position=NS(x=110.0, y=110.0, z=20.0),
                axis_maximum=NS(z=255.0),
                extruder="extruder",
            )
        },
        {
            "gcode_move": NS(
                gcode_position=NS(z=19.9), homing_origin=NS(x=0.0, y=0.0, z=0.1)
            )
        },
    ],
)
def test_fault_or_changed_state_refuses_scan(changes):
    with pytest.raises(ValueError):
        render("VI_CHECK", context(**changes))


def test_safe_move_is_z_only_and_bounded():
    script = render("VI_MOVE", context(), Z=29.9)
    assert "G1 Z29.9 F300" in script and "VI_CHECK" in script
    assert "G28" not in script and "G1 X" not in script


def test_return_does_not_resume_print_and_clear_lock_precedes_no_motion():
    script = render("VI_RETURN", context())
    assert (
        "RESTORE_GCODE_STATE NAME=VISION_INSPECTION_STATE MOVE=1 MOVE_SPEED=5" in script
    )
    assert "_VI_FINISH" in script and "RESUME" not in script
    done = render("_VI_FINISH", context())
    assert "vi_pending VALUE=0" in done


def test_wrong_return_position_keeps_persistent_lock():
    p = context()
    p["toolhead"].position.z = 21.0
    with pytest.raises(ValueError, match="return"):
        render("_VI_FINISH", p)


def test_reboot_cannot_clear_pending_lock():
    with pytest.raises(ValueError):
        render("VI_BEGIN", context(inspection={"active": 0}))


def test_different_transaction_cannot_move_or_return_someone_elses_inspection():
    p = context(inspection={"token": 123})
    with pytest.raises(ValueError, match="transaction"):
        render("VI_CHECK", p, TOKEN=456)


def test_begin_requires_nonzero_explicit_transaction_identity():
    p = context(inspection={"active": 0}, save_variables=NS(variables={}))
    with pytest.raises(ValueError, match="transaction"):
        render("VI_BEGIN", p, TOKEN=0)
