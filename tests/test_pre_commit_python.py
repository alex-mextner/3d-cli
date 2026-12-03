"""The shared hook must preserve staged CI selection and work on older branches."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_install_dev_hooks import (
    _common_hooks_dir,
    _install,
    _install_fake_dev,
    _make_repo,
    _mark_gate_fast_capable,
    _restrict_path_to_tools,
)

ROOT = Path(__file__).resolve().parents[1]


def _prepare_ci_gate(repo: Path, env: dict[str, str]) -> Path:
    client = repo / "scripts" / "test_runpod.py"
    client.write_text(
        "import json, os, pathlib, sys\n"
        "pathlib.Path(os.environ['CI_GATE_LOG']).write_text(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    log = repo / "ci-gate.json"
    env["CI_GATE_LOG"] = str(log)
    fake_pythonpath = repo / "fake-pythonpath"
    fake_pythonpath.mkdir()
    (fake_pythonpath / "yaml.py").write_text(
        "def safe_load(text):\n"
        "    return {'scripts': {'test': 'python3 scripts/test_runpod.py'}}\n",
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(fake_pythonpath)
    (repo / "rig.yaml").write_text("scripts:\n  test: python3 scripts/test_runpod.py\n")
    venv = repo / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    return log


@pytest.mark.parametrize("with_dev", [False, True])
def test_precommit_selects_staged_ci_snapshot(tmp_path: Path, with_dev: bool) -> None:
    repo, env = _make_repo(tmp_path)
    assert _install(repo, env).returncode == 0
    hook = _common_hooks_dir(repo, env) / "pre-commit"
    _restrict_path_to_tools(repo, env, ("bash", "git", "python3"))
    log = _prepare_ci_gate(repo, env)
    # A new branch still has the old gate: staged CI takes precedence over FAST_FLAG.
    _mark_gate_fast_capable(repo)
    dev_log = repo / "dev.log"
    if with_dev:
        _install_fake_dev(repo, env, run_log=dev_log)
    result = subprocess.run(["bash", str(hook)], cwd=repo, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    if with_dev:
        assert dev_log.read_text().splitlines() == [
            "has-script --repo-only test", "run --repo-only test -- --staged",
        ]
    else:
        assert json.loads(log.read_text()) == ["--staged"]


def test_installed_python_helper_works_without_new_branch_sources(tmp_path: Path) -> None:
    repo, env = _make_repo(tmp_path)
    assert _install(repo, env).returncode == 0
    hooks = _common_hooks_dir(repo, env)
    helper = hooks / "pre_commit.py"
    assert helper.is_file(), "shared hook must carry its helper for older linked worktrees"
    assert helper.read_bytes() == (ROOT / "scripts" / "hooks" / "pre_commit.py").read_bytes()
    # Simulate an older branch without either new hook source; no host hooks are used.
    shutil.rmtree(repo / "scripts")
    marker = repo / "gate-ran"
    _install_fake_dev(repo, env, marker=marker)
    result = subprocess.run(
        ["bash", str(hooks / "pre-commit")], cwd=repo, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.exists()
    assert os.access(hooks / "pre-commit", os.X_OK)
