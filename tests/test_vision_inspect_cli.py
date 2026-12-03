from __future__ import annotations
import pytest
from commands import vision_inspect
from errors import UsageError

GUARD = """{% if printer.save_variables.variables.vi_pending|default(0)|int or printer['gcode_macro _VI_STATE'].active|int %}
{action_raise_error("Camera inspection/recovery pending; verified return required")}
{% endif %}
"""


def test_live_moonraker_strips_comments_but_guard_still_verifies():
    config = {
        "gcode_macro VI_BEGIN": {},
        "gcode_macro _VI_STATE": {"variable_token": "0"},
        "gcode_macro RESUME": {"gcode": GUARD + "RESUME_BASE"},
        "gcode_macro START_PRINT": {"gcode": GUARD + "G28"},
    }
    vision_inspect.require_interlocks(config)


@pytest.mark.parametrize("prefix", ["G28\n", "RESUME_BASE\n"])
def test_guard_after_motion_is_not_an_interlock(prefix):
    config = {
        "gcode_macro VI_BEGIN": {},
        "gcode_macro _VI_STATE": {"variable_token": "0"},
        "gcode_macro RESUME": {"gcode": prefix + GUARD},
        "gcode_macro START_PRINT": {"gcode": GUARD + "G28"},
    }
    with pytest.raises(UsageError):
        vision_inspect.require_interlocks(config)


def test_missing_guard_is_refused():
    with pytest.raises(UsageError):
        vision_inspect.require_interlocks({})
