"""Regression checks for the local and CI test-gate dependency contract."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _pyproject_list(name: str) -> list[str]:
    tomllib = pytest.importorskip("tomllib", reason="pyproject parsing uses the Python 3.11 stdlib TOML parser")
    pyproject = cast(dict[str, Any], tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8")))
    value: object = pyproject
    for part in name.split("."):
        if not isinstance(value, dict) or part not in value:
            raise AssertionError(f"pyproject.toml must define {name} as a list")
        value = value[part]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise AssertionError(f"pyproject.toml {name} must be a list of strings")
    return value


def _declared_dependency_names(requirements: list[str]) -> set[str]:
    names: set[str] = set()
    for requirement in requirements:
        name = re.split(r"[<>=!~;\[]", requirement, maxsplit=1)[0]
        names.add(name.strip().lower().replace("_", "-"))
    return names


def _rig_test_script() -> str:
    yaml = pytest.importorskip("yaml", reason="rig.yaml parsing uses PyYAML from the core dependency set")
    rig = cast(dict[str, Any], yaml.safe_load((ROOT / "rig.yaml").read_text(encoding="utf-8")))
    scripts = rig.get("scripts")
    if not isinstance(scripts, dict):
        raise AssertionError("rig.yaml must define top-level scripts")
    script = scripts.get("test")
    if not isinstance(script, str) or not script.strip():
        raise AssertionError("rig.yaml scripts.test must be a non-empty command string")
    return script


def _test_script_tool_dependencies() -> set[str]:
    import runpy

    profile = runpy.run_path(str(ROOT / "scripts/test_ci_receipt.py"))["GATE_ARGV"]
    return {profile[index + 1] for index, arg in enumerate(profile[:-1]) if arg == "--with"}


def test_rig_yaml_declares_the_fixed_native_ci_client() -> None:
    assert shlex.split(_rig_test_script()) == ["python3", "scripts/test_ci.py"]
    assert {"ruff", "pytest", "mypy", "yamllint"} <= _test_script_tool_dependencies()


def test_dev_extra_covers_the_local_test_gate_runtime() -> None:
    runtime = _declared_dependency_names(_pyproject_list("project.dependencies"))
    dev = _declared_dependency_names(_pyproject_list("project.optional-dependencies.dev"))

    missing = sorted(_test_script_tool_dependencies() - runtime - dev)

    assert not missing, (
        "`dev run test` resolves its tools from the dev/runtime dependency set; missing from "
        f"pyproject.toml: {', '.join(missing)}"
    )


def test_rig_test_script_rejects_pytest_selectors_before_external_tools(tmp_path: Path) -> None:
    script = _rig_test_script()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    # No git, gh, rig or provider is reachable in this hermetic command test.
    env = dict(os.environ, PATH=str(fake_bin))
    result = subprocess.run(
        ["/bin/sh", "-c", f"{script} -k registry"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    owned_logs = set(re.findall(r"log=(/tmp/test-ci-[^\s]+\.log)", result.stderr))
    try:
        assert result.returncode == 2, result.stdout + result.stderr
        assert "pytest selectors" in result.stderr
        assert len(owned_logs) == 1
        log = Path(next(iter(owned_logs)))
        assert log.stat().st_mode & 0o777 == 0o600
        assert "exit=2" in log.read_text(encoding="utf-8")
    finally:
        for name in owned_logs:
            Path(name).unlink(missing_ok=True)


def test_dev_extra_keeps_ci_coverage_dependencies_installable() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "--cov=lib" in workflow
    assert "--cov-fail-under=80" in workflow

    dev = _declared_dependency_names(_pyproject_list("project.optional-dependencies.dev"))

    assert "pytest-cov" in dev


def test_ruff_selects_the_perf_and_bug_class_rule_families() -> None:
    selected = set(_pyproject_list("tool.ruff.lint.select"))
    assert {"E4", "E7", "E9", "F", "PERF", "C4", "SIM", "B", "UP"} <= selected


def _run_gate_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("run_gate_under_test", ROOT / "tests" / "run_gate.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gate_shellchecks_every_tracked_shell_script() -> None:
    if not (ROOT / ".git").exists():
        pytest.skip("shell-file discovery uses git ls-files")
    files = set(_run_gate_module().shell_files(str(ROOT)))
    assert {
        "scripts/install-dev-hooks.sh",
        "scripts/hooks/pre-commit",
        "assets/templates/pre-commit",
        "ci/secret-scan/secret-scan.sh",
    } <= files
    assert not any(f.endswith(".py") for f in files)


def test_gate_skips_shellcheck_loudly_when_binary_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = _run_gate_module()
    monkeypatch.setattr(gate.shutil, "which", lambda _name: None)
    assert gate.run_shellcheck(str(ROOT)) == 0
    out = capsys.readouterr().out
    assert "SKIP shellcheck" in out
    assert "brew install shellcheck" in out
    assert "apt-get install shellcheck" in out


def test_ci_installs_and_runs_shellcheck() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert re.search(r"apt-get install -y[^\n]*\bshellcheck\b", workflow)
    assert "Run shellcheck" in workflow


def test_agenttools_dev_runner_appends_extra_args_when_available(tmp_path: Path) -> None:
    pytest.importorskip("agenttools_dev.cli", reason="agent-tools dev CLI is supplied by the broader dev-cli work")

    env = dict(os.environ)
    recorder = tmp_path / "record_args.py"
    recorder.write_text(
        "from __future__ import annotations\n"
        "import json\n"
        "import pathlib\n"
        "import sys\n"
        "pathlib.Path('args.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (tmp_path / "rig.yaml").write_text(
        f"scripts:\n  test: {shlex.quote(sys.executable)} {shlex.quote(str(recorder))}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "agenttools_dev",
            "run",
            "test",
            "--",
            "-k",
            "registry",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((tmp_path / "args.json").read_text(encoding="utf-8")) == ["-k", "registry"]


def test_cli_help_explains_deliberate_source_selection_and_terminal_retry(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    result = subprocess.run(
        [str(fake_bin / "python3"), str(ROOT / "scripts/test_ci.py"), "--help"],
        cwd=ROOT, env=dict(os.environ, PATH=str(fake_bin)),
        capture_output=True, text=True, check=False,
    )
    owned_logs = set(re.findall(r"log=(/tmp/test-ci-[^\s]+\.log)", result.stderr))
    try:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "--staged --retry" in result.stdout
        assert "New files must be staged deliberately" in result.stdout
        assert "base HEAD must already be public" in result.stdout
        assert "legacy hook compatibility; selects the index" in result.stdout
        assert len(owned_logs) == 1
    finally:
        for name in owned_logs:
            Path(name).unlink(missing_ok=True)
