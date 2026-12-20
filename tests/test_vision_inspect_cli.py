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


def test_capture_records_absolute_paths_even_with_relative_output(
    tmp_path, monkeypatch
):
    from pathlib import Path
    from types import SimpleNamespace
    from contextlib import nullcontext
    from printer_ops import inspection_motion, camera, bed_light

    monkeypatch.chdir(tmp_path)
    dev = SimpleNamespace(name="fixture")
    frame_camera = SimpleNamespace(
        keepalive=lambda: None, grab=lambda: SimpleNamespace(jpeg=b"fixture")
    )
    monkeypatch.setattr(camera, "camera_spec", lambda d: None)
    monkeypatch.setattr(camera, "open_camera", lambda *a: frame_camera)
    monkeypatch.setattr(
        bed_light,
        "LightSession",
        lambda *a, **kw: nullcontext(SimpleNamespace(on=lambda: None)),
    )
    paths = []

    def fake_scan(adapter, offsets, journal, capture):
        paths.append(capture(0, {}))
        return {"status": "restored", "errors": []}

    monkeypatch.setattr(inspection_motion, "scan", fake_scan)
    assert (
        vision_inspect._capture(
            SimpleNamespace(out=Path("relative")), dev, object(), [10]
        )
        == 0
    )
    assert Path(paths[0]).is_absolute() and Path(paths[0]).exists()
