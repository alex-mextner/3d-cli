"""`3d printer bed reference NAME` list / --show / --check / --reset / --capture --heights (issue #789), end to
end through bin/3d against a loopback fake Moonraker that serves a real U1 frame (tests/data/bed) and obeys the
chamber light. Nothing here is a physical observation: the printer, its light and its camera are fakes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .test_printer_bed_workflows import (
    LIGHT_OFF,
    LIGHT_ON,
    LightMoonraker,
    u1_after_job,
    write_u1 as write_base_u1,
)
from .test_printer_bed_calibrate import write_config
from .workflow_helper import run_cli

pytest.importorskip("numpy")
pytest.importorskip("cv2")


class MovingMoonraker(LightMoonraker):
    """The same printer, whose toolhead follows the `G1 Z..` of a script (so the settle reads what was commanded)."""

    def run_script(self, script: str) -> str | None:
        for line in script.splitlines():
            if line.startswith("G1 Z"):
                z = float(line.split()[1][1:])
                self.status["toolhead"]["position"][2] = z
                self.status["gcode_move"]["gcode_position"][2] = z
                self.status["motion_report"]["live_position"][2] = z
        return super().run_script(script)


def homed_light_u1(state: str = "complete") -> MovingMoonraker:
    moon = u1_after_job(state)
    moon.status["toolhead"] = {"position": [5.0, 5.0, 10.0, 0.0], "homed_axes": "xyz",
                                "print_time": 100., "estimated_print_time": 101.}
    moon.status["idle_timeout"] = {"state": "Ready"}
    moon.status["motion_report"] = {"live_position": [5., 5., 10., 0.],
                                     "live_velocity": 0., "live_extruder_velocity": 0.}
    moon.status["gcode_move"] = {"gcode_position": [5.0, 5.0, 10.0, 0.0]}
    moon.status['virtual_sdcard']['is_active'] = state == 'printing'
    moon.status['pause_resume'] = {'is_paused': state == 'paused'}
    image = (Path(__file__).resolve().parents[1] / 'data/bed/u1_z10_clear_ref.jpg').read_bytes()
    return MovingMoonraker(status=moon.status, camera=image, lit=False)


BED = "{enabled: true, interval_s: 0.2, light: {settle_s: 0}, reference_park_xy: [5, 5]}"


def write_u1(tmp_path: Path, moon: MovingMoonraker) -> None:
    write_base_u1(tmp_path, moon, BED)


def ref_files(tmp_path: Path) -> dict[str, bytes]:
    root = tmp_path / "xdg-data" / "3d-cli" / "bed" / "u1"
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_list_show_check_reset_walk_a_captured_reference_and_change_only_what_they_name(
    tmp_path: Path,
) -> None:
    moon = homed_light_u1()
    with moon.serve():
        write_u1(tmp_path, moon)
        assert (
            run_cli(
                tmp_path, "printer", "bed", "reference", "u1", "--capture", "--confirm-empty", "TEST: plate inspected clear"
            ).returncode
            == 0
        )
        before = ref_files(tmp_path)
        listed = run_cli(tmp_path, "printer", "bed", "reference", "u1", "--json")
        shown = run_cli(
            tmp_path, "printer", "bed", "reference", "u1", "--show", "--z", "10"
        )
        checked = run_cli(
            tmp_path,
            "printer",
            "bed",
            "reference",
            "u1",
            "--check",
            "--z",
            "10",
            "--json",
        )
        read_only = ref_files(tmp_path)
        reset = run_cli(
            tmp_path,
            "printer",
            "bed",
            "reference",
            "u1",
            "--reset",
            "--z",
            "10",
            "--why",
            "blurred",
            "--json",
        )
        after_reset = ref_files(tmp_path)
        relisted = run_cli(tmp_path, "printer", "bed", "reference", "u1", "--json")
        no_scope = run_cli(tmp_path, "printer", "bed", "reference", "u1", "--reset")
        script_lines = list(moon.scripts)

    assert listed.returncode == 0, listed.stderr
    [row] = json.loads(listed.stdout)
    assert (
        row["z"] == 10.0 and row["status"] == "valid" and row["light_verified"] is True
    )
    assert row["job_watch"]["usable"] is True
    assert shown.returncode == 0, shown.stderr
    assert "VALID" in shown.stdout and "validation:  PASS" in shown.stdout
    assert checked.returncode == 0, checked.stderr
    assert json.loads(checked.stdout)[0]["ok"] is True
    # list / show write nothing into the store but the overlay beside it; check may only add to the record
    assert {
        k: v for k, v in read_only.items() if k in before and k.endswith(".jpg")
    } == {k: v for k, v in before.items() if k.endswith(".jpg")}
    assert reset.returncode == 0, reset.stderr
    res = json.loads(reset.stdout)
    assert (
        res["deleted"] is False and res["generation"] == 1 and len(res["revoked"]) == 1
    )
    assert set(read_only) <= set(
        after_reset
    )  # a reset revokes: no picture is moved or removed
    assert [r["status"] for r in json.loads(relisted.stdout)] == ["revoked"]
    assert (
        no_scope.returncode != 0
        and "exactly one scope" in no_scope.stderr + no_scope.stdout
    )
    assert (
        LIGHT_ON in script_lines[0] or script_lines == []
    )  # only the capture touched the light


def test_capture_heights_takes_a_lit_validated_set_in_one_trip_and_puts_the_light_and_z_back(
    tmp_path: Path,
) -> None:
    moon = homed_light_u1()
    with moon.serve():
        write_config(tmp_path, moon, BED)
        out = run_cli(
            tmp_path,
            "printer",
            "bed",
            "reference",
            "u1",
            "--capture",
            "--confirm-empty",
            "TEST: plate inspected clear",
            "--heights",
            "30,70",
            "--part-height",
            "0",
            "--json",
        )
        listed = run_cli(tmp_path, "printer", "bed", "reference", "u1", "--json")
        lit_at_end = moon.lit
        scripts = [line for sc in moon.scripts for line in sc.splitlines()]

    assert out.returncode == 0, out.stdout + out.stderr
    res = json.loads(out.stdout)
    assert res["published"] is True and res["view"]["restored"] is True
    assert sorted(r["z"] for r in json.loads(listed.stdout)) == [30.0, 70.0]
    assert all(
        r["status"] == "valid" and r["light_verified"]
        for r in json.loads(listed.stdout)
    )
    assert lit_at_end is False
    assert scripts[0] == LIGHT_ON and scripts[-1] == LIGHT_OFF
    assert scripts.count(LIGHT_ON) == 1
    assert [s for s in scripts if s.startswith("G1")][-1].startswith(
        "G1 Z10.000"
    )  # the bed is back at its rest Z


@pytest.mark.parametrize(
    ("state", "homed", "word"),
    [("printing", "xyz", "printing"), ("complete", "", "not homed")],
)
def test_capture_heights_moves_nothing_unless_the_printer_is_idle_and_homed(
    tmp_path: Path, state: str, homed: str, word: str
) -> None:
    moon = homed_light_u1(state)
    moon.status["toolhead"]["homed_axes"] = homed
    with moon.serve():
        write_config(tmp_path, moon, BED)
        out = run_cli(
            tmp_path,
            "printer",
            "bed",
            "reference",
            "u1",
            "--capture",
            "--confirm-empty",
            "TEST: plate inspected clear",
            "--heights",
            "70",
        )
        scripts = list(moon.scripts)
        files = ref_files(tmp_path)

    assert out.returncode != 0 and word in out.stdout + out.stderr
    assert scripts == [] and files == {}
