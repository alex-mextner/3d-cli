"""The documented gate entry point has safe offline help and rejects test selectors."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, "scripts/test_runpod.py", *args], cwd=ROOT,
        capture_output=True, text=True, timeout=10,
    )
    for name in set(re.findall(r"log=(/tmp/test-ci-[^\s]+\.log)", result.stderr)):
        Path(name).unlink(missing_ok=True)
    return result


def test_runpod_gate_help_is_offline_and_documents_complete_gate() -> None:
    result = _run("--help")
    assert result.returncode == 0
    assert "--staged" in result.stdout
    assert "still runs every check" in result.stdout
    assert "--rerun" in result.stdout
    assert "Examples:" in result.stdout


def test_runpod_gate_rejects_reduced_test_selection_before_network() -> None:
    result = _run("-k", "one_test")
    assert result.returncode == 2
    assert "unrecognized arguments" in result.stderr
