"""Plate care policy must not invent glue or a precise washing date."""

import json
import pytest
from printer_ops import glue

NOW = 1800000000.0


@pytest.fixture(autouse=True)
def paths(tmp_path, monkeypatch):
    for env, sub in [("XDG_CONFIG_HOME", "config"), ("XDG_STATE_HOME", "state")]:
        monkeypatch.setenv(env, str(tmp_path / sub))
    monkeypatch.setattr(glue.time, "time", lambda: NOW)
    p = tmp_path / "config/3d-cli/plate-care.json"
    p.parent.mkdir(parents=True)
    p.write_text(
        json.dumps(
            {
                "u1": {
                    "enabled": True,
                    "plate_id": "u1_textured_pei",
                    "plate_type": "Textured PEI Plate",
                    "no_glue_materials": ["PLA", "TPU"],
                    "max_prints": 5,
                    "max_days": 7,
                }
            }
        )
    )
    return tmp_path


def history(_):
    return (lambda since: [], "test-history")


def gcode(tmp_path, types="PLA;TPU", plate="Textured PEI Plate"):
    p = tmp_path / "job.gcode"
    p.write_text(
        f"; curr_bed_type = {plate}\n; filament_type = {types}\n; filament used [g] = 100,5\n"
    )
    return p


def test_upload_routes_current_pla_tpu_to_cleaning_not_glue(tmp_path):
    lines = []
    glue.check_before_print(
        "u1",
        interactive=False,
        echo=lines.append,
        history_for=history,
        gcode=gcode(tmp_path),
    )
    assert not any("GLUE DUE" in line or "glue applied" in line for line in lines)
    assert any("plate care" in line.lower() for line in lines)


def test_petg_keeps_adhesive_policy(tmp_path):
    lines = []
    glue.check_before_print(
        "u1",
        interactive=False,
        echo=lines.append,
        history_for=history,
        gcode=gcode(tmp_path, "PETG;TPU"),
    )
    assert any("GLUE DUE" in line for line in lines)


def test_different_plate_keeps_original_policy(tmp_path):
    lines = []
    glue.check_before_print(
        "u1",
        interactive=False,
        echo=lines.append,
        history_for=history,
        gcode=gcode(tmp_path, plate="Engineering Plate"),
    )
    assert any("GLUE DUE" in line for line in lines)


def test_other_printer_unchanged():
    lines = []
    glue.check_before_print(
        "k1se", interactive=False, echo=lines.append, history_for=history
    )
    assert any("GLUE DUE" in line for line in lines)


def test_recent_report_does_not_fabricate_wash_time():
    from printer_ops import plate_care as C

    C.record("u1", recent=True, note="Owner said recently washed", now=NOW)
    v = C.evaluate("u1", history_for=history, now=NOW)
    assert v["washed_at"] is None
    assert v["reported_at"] is not None
    assert v["timing"] == "owner_report_recent_exact_time_unknown"
    assert not v["due"]


def test_exact_wash_and_print_limit():
    from printer_ops import plate_care as C

    C.record("u1", at=NOW - 3600, now=NOW)
    jobs = [
        {
            "job_id": str(i),
            "start_time": NOW - 60 + i,
            "status": "completed",
            "print_duration": 2,
        }
        for i in range(5)
    ]
    v = C.evaluate(
        "u1", history_for=lambda _: (lambda since: jobs, "test-history"), now=NOW
    )
    assert v["due"] and "prints" in v["fired"]


def test_recent_report_time_limit_is_explicitly_approximate():
    from printer_ops import plate_care as C

    C.record("u1", recent=True, now=NOW - 8 * 86400)
    v = C.evaluate("u1", history_for=history, now=NOW)
    assert v["due"] and "days" in v["fired"]
    assert v["timing"] == "owner_report_recent_exact_time_unknown"


def test_never_recorded_is_unknown_not_dirty():
    from printer_ops import plate_care as C

    v = C.evaluate("u1", history_for=history, now=NOW)
    assert v["status"] == "unknown"
    assert not v["due"]


def test_telegram_current_policy_never_demands_glue():
    note = glue.tg_note("u1", history_for=history)
    assert note and "Клей на столе" not in note and "очист" in note.lower()


def test_recent_wash_telegram_does_not_nag():
    from printer_ops import plate_care as C

    C.record("u1", recent=True, now=NOW)
    assert glue.tg_note("u1", history_for=history) is None


def test_invalid_printer_name_is_rejected():
    from printer_ops import plate_care as C

    from errors import UsageError

    with pytest.raises(UsageError):
        C.record("../u1", now=NOW)


def test_required_leveling_checks_live_switch_before_start(paths):
    from types import SimpleNamespace
    from printer_ops import plate_care as C
    from printer_ops.base import PrinterRefused

    cfg = paths / "config/3d-cli/plate-care.json"
    data = json.loads(cfg.read_text())
    data["u1"]["require_preprint_bed_leveling"] = True
    cfg.write_text(json.dumps(data))
    good = SimpleNamespace(
        query=lambda _: {"print_task_config": {"auto_bed_leveling": True}}
    )
    C.require_bed_leveling("u1", good)
    bad = SimpleNamespace(
        query=lambda _: {"print_task_config": {"auto_bed_leveling": False}}
    )
    with pytest.raises(PrinterRefused):
        C.require_bed_leveling("u1", bad)
    absent = SimpleNamespace(query=lambda _: {})
    with pytest.raises(PrinterRefused):
        C.require_bed_leveling("u1", absent)


def test_leveling_gate_does_not_touch_other_printers():
    from types import SimpleNamespace
    from printer_ops import plate_care as C

    def forbidden(_):
        raise AssertionError("unconfigured printer must not be queried")

    C.require_bed_leveling("k1se", SimpleNamespace(query=forbidden))
