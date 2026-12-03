"""The native CI adapter is discovered through Rig and receives structured input."""
from __future__ import annotations

import importlib
import io
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def modules(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("test_ci_provider"), importlib.import_module("test_ci_log")


@pytest.mark.parametrize("home_relative", [False, True])
def test_discovery_and_requests_use_configured_catalog_without_auth_in_payload(
    modules: tuple[Any, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_relative: bool,
) -> None:
    provider, logging = modules
    catalog = tmp_path / "catalog"
    monkeypatch.setenv("HOME", str(tmp_path))
    configured = "~/catalog" if home_relative else str(catalog)
    adapter = catalog / "ci/snapshot-tests/forgejo.py"
    adapter.parent.mkdir(parents=True)
    adapter.touch()
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        if command[0] == "rig":
            output = json.dumps(configured)
        elif command[-1] == "capabilities":
            output = json.dumps(provider.CAPABILITIES)
        else:
            output = json.dumps({"id": 12})
        return subprocess.CompletedProcess(command, 0, output, "START log=/tmp/forgejo-dispatch-owned.log\n")

    monkeypatch.setattr(provider.subprocess, "run", run)
    native = provider.Provider.discover(logging.RunLog(io.StringIO()))
    assert native.request("dispatch", payload={"workflow_sha": "a" * 40, "inputs": {"request_id": "b" * 32}}) == {"id": 12}
    assert calls[0][0] == ["rig", "config", "get", "agent_tools_source", "--global", "--json"]
    command, options = calls[-1]
    assert command == ["python3", str(adapter), "dispatch"]
    assert json.loads(options["input"]) == {"workflow_sha": "a" * 40, "inputs": {"request_id": "b" * 32}}
    assert options["start_new_session"] is True and "shell" not in options
    assert Path("/tmp/forgejo-dispatch-owned.log") in native.owned_logs


@pytest.mark.parametrize(("output", "code"), [
    ("{}", 0),
    ('"relative/catalog"', 0),
    ('"/trusted/catalog"', 2),
])
def test_invalid_catalog_resolution_refuses_before_adapter(
    modules: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, output: str, code: int,
) -> None:
    provider, logging = modules
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, code, output, "")

    monkeypatch.setattr(provider.subprocess, "run", run)
    with pytest.raises(provider.ProviderError, match="catalog"):
        provider.Provider.discover(logging.RunLog(io.StringIO()))
    assert len(calls) == 1


def test_adapter_failure_is_not_retried_and_logs_are_retained(
    modules: tuple[Any, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, logging = modules
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, "", "START log=/tmp/forgejo-run-owned.log\nFAILED request\n")

    monkeypatch.setattr(provider.subprocess, "run", run)
    native = provider.Provider(tmp_path / "forgejo.py", logging.RunLog(io.StringIO()))
    with pytest.raises(provider.ProviderError, match="exit 1"):
        native.request("dispatch", payload={})
    assert len(calls) == 1
    assert Path("/tmp/forgejo-run-owned.log") in native.owned_logs


def test_logs_include_run_job_attempt_and_request_identity(
    modules: tuple[Any, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, logging = modules
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "plain job log\n", "")

    monkeypatch.setattr(provider.subprocess, "run", run)
    native = provider.Provider(tmp_path / "forgejo.py", logging.RunLog(io.StringIO()))
    assert native.logs(12, 34, 2, "b" * 32) == "plain job log\n"
    assert calls[0][2:] == ["logs", "12", "34", "--attempt", "2", "--request-id", "b" * 32]


@pytest.mark.parametrize("command", [
    ["rig", "config", "get", "agent_tools_source", "--global", "--json"],
    ["python3", "/trusted/catalog/forgejo.py", "main"],
    ["gh", "api", "repos/alex-mextner/3d-cli/git/commits/base"],
])
def test_native_commands_do_not_inherit_commit_git_routing(
    modules: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, command: list[str],
) -> None:
    provider, _ = modules
    routing = {"GIT_DIR": "/foreign/.git", "GIT_WORK_TREE": "/foreign",
               "GIT_INDEX_FILE": "/foreign/index", "GIT_CONFIG_COUNT": "1",
               "GIT_CONFIG_KEY_0": "remote.origin.url", "GIT_CONFIG_VALUE_0": "test-only"}
    for key, value in routing.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GH_TOKEN", "test-only-auth")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/test-only/agent.sock")
    observed: list[dict[str, str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv == command
        observed.append(dict(kwargs.get("env", os.environ)))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(provider.subprocess, "run", run)
    assert provider.execute(command).returncode == 0
    child = observed[0]
    assert not any(key.startswith("GIT_") for key in child)
    assert child["GH_TOKEN"] == "test-only-auth"
    assert child["SSH_AUTH_SOCK"] == "/test-only/agent.sock"
    assert child["PATH"] == os.environ["PATH"]
    for key, value in routing.items():
        assert os.environ[key] == value
