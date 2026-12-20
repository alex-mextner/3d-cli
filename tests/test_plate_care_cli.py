"""Run the actual dispatcher against isolated maintenance records, no printer writes."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_plate_care_command_recent_and_exact(tmp_path):
    env = dict(
        os.environ,
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_STATE_HOME=str(tmp_path / "state"),
    )
    cfg = tmp_path / "config/3d-cli"
    cfg.mkdir(parents=True)
    (cfg / "plate-care.json").write_text(
        json.dumps(
            {
                "u1": {
                    "enabled": True,
                    "plate_id": "textured",
                    "plate_type": "Textured PEI Plate",
                    "no_glue_materials": ["PLA", "TPU"],
                }
            }
        )
    )
    recent = subprocess.run(
        [
            sys.executable,
            str(ROOT / "bin/3d"),
            "plate-care",
            "reported-recent",
            "--printer",
            "u1",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert recent.returncode == 0, recent.stderr
    assert json.loads(recent.stdout)["washed_at"] is None
    exact = subprocess.run(
        [
            sys.executable,
            str(ROOT / "bin/3d"),
            "plate-care",
            "washed",
            "--printer",
            "u1",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert exact.returncode == 0, exact.stderr
    assert json.loads(exact.stdout)["washed_at"]
    assert len(json.loads(exact.stdout)["previous_records"]) == 1


def test_cli_recent_cannot_claim_an_exact_date(tmp_path):
    env = dict(
        os.environ,
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_STATE_HOME=str(tmp_path / "state"),
    )
    r = subprocess.run(
        [
            sys.executable,
            str(ROOT / "bin/3d"),
            "plate-care",
            "reported-recent",
            "--printer",
            "u1",
            "--at",
            "2026-01-01",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode != 0 and "exact" in r.stderr.lower()


def test_help_is_offline_and_mentions_uncertain_date(tmp_path):
    r = subprocess.run(
        [sys.executable, str(ROOT / "bin/3d"), "plate-care", "--help"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and "UNKNOWN" in r.stdout
