from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_bed_inspect_help_is_available_without_device_access() -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "lib")}
    proc = subprocess.run(
        [sys.executable, str(ROOT / "bin/3d"), "printer", "bed", "inspect", "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--heights" in proc.stdout and "--report" in proc.stdout
    assert "never resumes" in proc.stdout.lower()


def test_saved_report_evaluation_is_historical_and_checks_bytes(tmp_path: Path) -> None:
    import hashlib
    import json

    records = []
    for i in range(3):
        path = tmp_path / f"frame-{i}.jpg"
        path.write_bytes(f"fixture-{i}".encode())
        records.append(
            {
                "path": str(path),
                "observation": {
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "captured_at": 100 + i,
                    "modified_at": 100 + i,
                    "view_key": "10",
                    "z": 10,
                    "bed": "clear",
                    "plate": "present",
                    "light_on": True,
                    "reference_valid": True,
                    "view_fraction": 0.99,
                    "problems": [],
                },
            }
        )
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(
            {
                "observations": records,
                "restored": True,
                "errors": [],
                "capture_complete": True,
                "expected_views": ["10"],
            }
        )
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "bin/3d"),
            "printer",
            "bed",
            "inspect",
            "--report",
            str(report),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["historical"] is True and result["current_bed_inspected"] is False
    assert result["automatic_action"] == "none"


def test_paused_file_guard_refuses_running_job_without_any_writes(
    tmp_path: Path,
) -> None:
    from printer_fakes import FakeMoonraker, u1_status, write_devices
    from .workflow_helper import run_cli

    moon = FakeMoonraker(status=u1_status("printing", "approved.gcode", 0.2))
    with moon.serve():
        write_devices(tmp_path / "xdg-config", moon=moon)
        result = run_cli(
            tmp_path,
            "printer",
            "bed",
            "inspect",
            "u1",
            "--paused-file",
            "approved.gcode",
            "--out",
            str(tmp_path / "capture"),
        )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "pause or exact job no longer matches" in result.stderr
    assert moon.writes() == []
    assert not (tmp_path / "capture").exists()
