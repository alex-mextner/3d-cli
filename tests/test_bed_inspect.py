from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import bed_inspect
from bed_inspect_fakes import CFG, Camera, Light, Printer, device, judge
from errors import ThreeDError


def run(tmp_path: Path, printer: Printer, **options: Any) -> dict[str, Any]:
    return bed_inspect.inspect_bed(
        device(),
        CFG,
        adapter=printer,
        camera=options.pop("camera", Camera(printer)),
        out=tmp_path / "capture",
        sleep=lambda _: None,
        clock=lambda: 200.0,
        light_factory=Light,
        judge=judge,
        **options,
    )


def test_stationary_series_saves_all_raw_frames_and_telemetry_without_motion(
    tmp_path: Path,
) -> None:
    printer = Printer()
    result = run(tmp_path, printer)
    assert result["bed"] == "clear"
    assert not printer.scripts
    doc = json.loads((tmp_path / "capture/report.json").read_text())
    assert len(doc["observations"]) == 3
    assert all(Path(row["path"]).exists() for row in doc["observations"])
    assert all(
        row["telemetry"]["before"]["homed_axes"] == "xyz" for row in doc["observations"]
    )
    assert (
        doc["automatic_action"] == "none" and doc["reconstruction"] == "not_performed"
    )


@pytest.mark.parametrize("state", ["paused", "printing"])
def test_active_job_can_be_photographed_but_never_certified_empty(
    tmp_path: Path, state: str
) -> None:
    printer = Printer(state)
    result = run(tmp_path, printer)
    assert result["bed"] == "unknown" and len(result["observations"]) == 3
    assert not printer.scripts


def test_unhomed_z_is_not_interpreted_as_a_real_view(tmp_path: Path) -> None:
    printer = Printer()
    printer.homed = "xy"
    assert run(tmp_path, printer)["bed"] == "unknown"
    assert not printer.scripts


def test_duplicate_camera_cannot_establish_clear_bed(tmp_path: Path) -> None:
    printer = Printer()
    assert (
        run(tmp_path, printer, camera=Camera(printer, frozen=True))["bed"] == "unknown"
    )


def test_camera_failure_is_a_durable_unknown_not_a_clearance(tmp_path: Path) -> None:
    printer = Printer()
    result = run(tmp_path, printer, camera=Camera(printer, fail=True))
    assert result["bed"] == "unknown" and result["errors"]
    assert (tmp_path / "capture/report.json").exists()


def test_state_race_during_exposure_invalidates_the_series(tmp_path: Path) -> None:
    printer = Printer()
    camera = Camera(printer)
    camera.race = True
    assert run(tmp_path, printer, camera=camera)["bed"] == "unknown"
    assert not printer.scripts


def test_height_scan_defaults_to_read_only_plan(tmp_path: Path) -> None:
    printer = Printer()
    result = run(tmp_path, printer, heights=[30, 60], part_height=0)
    assert result["dry_run"] is True and result["planned_heights"] == [30, 60]
    assert not printer.scripts


@pytest.mark.parametrize("state", ["paused", "printing"])
def test_height_scan_refuses_active_job_even_with_yes(
    tmp_path: Path, state: str
) -> None:
    printer = Printer(state)
    with pytest.raises(ThreeDError):
        run(tmp_path, printer, heights=[30, 60], part_height=0, yes=True)
    assert not printer.scripts


def test_idle_multiview_scan_restores_and_saves_three_frames_per_height(
    tmp_path: Path,
) -> None:
    printer = Printer()
    result = run(tmp_path, printer, heights=[30, 60], part_height=0, yes=True)
    assert result["bed"] == "clear" and result["restored"] is True
    assert printer.z == 70 and len(result["observations"]) == 6
    assert all(
        not any(word in script for word in ("G28", "CANCEL", "RESUME", "G1 X", "G1 Y"))
        for script in printer.scripts
    )


def test_bad_final_height_is_rejected_before_first_move(tmp_path: Path) -> None:
    printer = Printer()
    with pytest.raises(ThreeDError):
        run(tmp_path, printer, heights=[30, 300], part_height=0, yes=True)
    assert not printer.scripts


def test_restore_does_not_move_a_new_print(tmp_path: Path) -> None:
    printer = Printer()
    printer.change_on_move = True
    result = run(tmp_path, printer, heights=[30, 60], part_height=0, yes=True)
    assert result["restored"] is False and result["bed"] == "unknown"
    assert len(printer.scripts) == 1


def test_existing_output_is_never_overwritten(tmp_path: Path) -> None:
    printer = Printer()
    (tmp_path / "capture").mkdir()
    with pytest.raises(ThreeDError):
        run(tmp_path, printer)
    assert not printer.scripts


@pytest.fixture(autouse=True)
def isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(var, str(tmp_path / var))


def test_saved_replay_verifies_images_and_never_claims_current_bed(
    tmp_path: Path,
) -> None:
    printer = Printer()
    run(tmp_path, printer)
    result = bed_inspect.replay(tmp_path / "capture/report.json")
    assert result["historical"] is True and result["current_bed_inspected"] is False
    (tmp_path / "capture/frame-000.jpg").write_bytes(b"modified")
    with pytest.raises(ThreeDError):
        bed_inspect.replay(tmp_path / "capture/report.json")


def test_changed_job_between_frames_cannot_form_a_single_clearance(
    tmp_path: Path,
) -> None:
    printer = Printer()
    camera = Camera(printer)
    original = camera.grab

    def changing_grab() -> Any:
        frame = original()
        printer.filename = f"job-{camera.calls}.gcode"
        return frame

    camera.grab = changing_grab  # type: ignore[method-assign]
    assert run(tmp_path, printer, camera=camera)["bed"] == "unknown"


def test_interrupt_keeps_partial_report_and_raw_frame(tmp_path: Path) -> None:
    printer = Printer()
    camera = Camera(printer)
    original = camera.grab

    def interrupted() -> Any:
        if camera.calls:
            raise KeyboardInterrupt
        return original()

    camera.grab = interrupted  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, printer, camera=camera)
    doc = json.loads((tmp_path / "capture/report.json").read_text())
    assert doc["bed"] == "unknown" and len(doc["observations"]) == 1


def test_interrupted_scan_records_failed_restore_without_touching_new_print(
    tmp_path: Path,
) -> None:
    printer = Printer()
    printer.change_on_move = True
    camera = Camera(printer)
    original = camera.grab

    def interrupted() -> Any:
        if camera.calls:
            raise KeyboardInterrupt
        return original()

    camera.grab = interrupted  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, printer, camera=camera, heights=[30, 60], part_height=0, yes=True)
    doc = json.loads((tmp_path / "capture/report.json").read_text())
    assert doc["restored"] is False and doc["restore_error"]
    assert doc["bed"] == "unknown" and len(printer.scripts) == 1


def test_automatic_capture_requires_exact_paused_job_and_no_scan(
    tmp_path: Path,
) -> None:
    printer = Printer("printing")
    with pytest.raises(ThreeDError):
        run(tmp_path, printer, paused_file=printer.filename)
    assert not printer.scripts and not (tmp_path / "capture").exists()
    printer.state = "paused"
    with pytest.raises(ThreeDError):
        run(tmp_path, printer, paused_file="different.gcode")
    with pytest.raises(ThreeDError):
        run(
            tmp_path,
            printer,
            paused_file=printer.filename,
            heights=[30],
            part_height=0,
            yes=True,
        )
    assert not printer.scripts


def test_automatic_capture_refuses_manual_or_other_fault_pause(tmp_path: Path) -> None:
    printer = Printer("paused")
    with pytest.raises(ThreeDError):
        run(tmp_path, printer, paused_file=printer.filename)
    assert not (tmp_path / "capture").exists()


def test_native_pause_series_is_saved_but_never_certifies_empty(tmp_path: Path) -> None:
    class NativePause(Printer):
        def query(self, objects: str) -> dict[str, Any]:
            result = super().query(objects)
            result["print_stats"]["exception"] = {"id": 532, "code": 1}
            return result

    printer = NativePause("paused")
    result = run(tmp_path, printer, paused_file=printer.filename)
    assert len(result["observations"]) == 3 and result["bed"] == "unknown"
    assert result["paused_file"] == printer.filename
    assert not printer.scripts
