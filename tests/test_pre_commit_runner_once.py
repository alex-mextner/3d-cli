"""A resolved test script runs once even when its exit code resembles a CLI error."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from test_install_dev_hooks import (
    _install_fake_rig_test_gate,
    _make_repo,
    _restrict_path_to_tools,
)


@pytest.mark.parametrize("gate_exit", [0, 1, 2, 127])
@pytest.mark.parametrize("with_dev", [True, False])
def test_hook_executes_one_gate_and_preserves_its_status(
    tmp_path: Path, gate_exit: int, with_dev: bool,
) -> None:
    repo, env = _make_repo(tmp_path)
    _restrict_path_to_tools(repo, env, ("bash", "git", "python3"))
    calls = tmp_path / "gate-calls.log"
    _install_fake_rig_test_gate(
        repo, env, run_log=calls, exit_code=gate_exit, with_uv=True,
    )
    if with_dev:
        dev = repo / "fake-bin" / "dev"
        dev.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "has-script" ]; then exit 0; fi\n'
            "exec uv run python tests/run_gate.py\n",
            encoding="utf-8",
        )
        dev.chmod(0o755)

    result = subprocess.run(
        ["bash", str(repo / "scripts" / "hooks" / "pre-commit")],
        cwd=repo, env=env, capture_output=True, text=True, check=False,
    )

    assert result.returncode == gate_exit, result.stdout + result.stderr
    assert len(calls.read_text().splitlines()) == 1, "a started gate must never be retried"
