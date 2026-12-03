"""The gate must test an immutable source tree and clean only its own pod."""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def module(name: str) -> Any:
    assert (SCRIPTS / f"{name}.py").is_file(), f"Missing required RunPod gate module: {name}"
    monkey_path = str(SCRIPTS)
    if monkey_path not in sys.path:
        sys.path.insert(0, monkey_path)
    return importlib.import_module(name)


def git(root: Path, *args: str) -> str:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output(["git", *args], cwd=root, env=clean, text=True).strip()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    git(root, "init", "--quiet")
    git(root, "config", "user.name", "Gate fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "core.hooksPath", str(tmp_path / "empty-hooks"))
    (root / "file.txt").write_text("base\n")
    git(root, "add", "file.txt")
    git(root, "commit", "--quiet", "-m", "fixture base")
    return root


def test_export_tests_the_selected_index_and_preserves_source(source: Path, tmp_path: Path) -> None:
    capture = module("test_snapshot")
    export = module("test_runpod_source")
    (source / "file.txt").write_text("staged\n")
    git(source, "add", "file.txt")
    (source / "file.txt").write_text("unstaged\n")
    (source / "private-untracked.txt").write_text("must stay local\n")
    before = git(source, "write-tree")
    head = git(source, "rev-parse", "HEAD")
    snapshot = capture.capture_snapshot(source, mode="staged", scratch_dir=tmp_path / "capture")
    destination = tmp_path / "export"
    export.export_tree(source, snapshot, destination)
    assert (destination / "file.txt").read_text() == "staged\n"
    assert not (destination / "private-untracked.txt").exists()
    assert git(destination, "write-tree") == snapshot.expected_tree
    assert git(source, "write-tree") == before
    assert git(source, "rev-parse", "HEAD") == head
    assert (source / "file.txt").read_text() == "unstaged\n"


def test_export_refuses_existing_destination_without_removing_it(source: Path, tmp_path: Path) -> None:
    capture = module("test_snapshot")
    export = module("test_runpod_source")
    snapshot = capture.capture_snapshot(source, scratch_dir=tmp_path / "capture")
    target = tmp_path / "existing"
    target.mkdir()
    (target / "owned-by-someone-else").write_text("keep")
    with pytest.raises(capture.SnapshotError, match="already exists"):
        export.export_tree(source, snapshot, target)
    assert (target / "owned-by-someone-else").read_text() == "keep"


def test_native_command_runs_full_gate_with_explicit_dev_dependencies(tmp_path: Path) -> None:
    gate = module("test_runpod")
    capture = module("test_snapshot")
    snap = capture.Snapshot("staged", "a" * 40, "b" * 40, "c" * 64, "d" * 40, b"patch")
    command = gate.native_command(Path("/opt/runpod-run"), snap, "rr-host-3d-gate-123", rerun=False)
    assert command[:3] == ["/opt/runpod-run", "--name", "rr-host-3d-gate-123"]
    assert "--no-python" in command
    assert "--root" not in command and "--ttl" not in command
    remote = command[command.index("--") + 1:]
    assert remote[:8] == ["uv", "run", "--frozen", "--python", "3.11", "--extra", "dev", "python"]
    assert remote[8] == "scripts/test_runpod_remote.py"
    assert "--fast" not in remote and "-k" not in remote
    assert remote[remote.index("--tree") + 1] == snap.expected_tree
    assert remote[remote.index("--base") + 1] == snap.base_sha
    assert remote[remote.index("--patch-sha256") + 1] == snap.patch_sha256


def test_old_fast_argument_selects_staged_snapshot_not_less_testing() -> None:
    gate = module("test_runpod")
    assert gate.options(["--fast"]).staged is True
    with pytest.raises(SystemExit) as error:
        gate.options(["-k", "tiny_subset"])
    assert error.value.code == 2


def test_cleanup_targets_exact_owned_name_and_checks_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = module("test_runpod_transport")
    calls: list[list[str]] = []
    def execute(command: list[str], **_kwargs: Any) -> tuple[int, str]:
        calls.append(command)
        return 0, "no pods created by runpod-run\naccount total: $0/h across 0 pod(s)\n"
    monkeypatch.setattr(transport, "short_command", execute)
    log = module("test_ci_log").RunLog(__import__("io").StringIO())
    assert transport.stop_owned_pod(Path("/opt/runpod-run"), "rr-host-3d-gate-123", Path("/tmp"), log)
    assert calls == [["/opt/runpod-run", "--stop", "rr-host-3d-gate-123"], ["/opt/runpod-run", "--status"]]


def test_cleanup_does_not_claim_success_while_named_pod_remains(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = module("test_runpod_transport")
    values = iter([(0, "termination requested\n"), (0, "abc rr-host-3d-gate-123 RUNNING 0.16\n")])
    monkeypatch.setattr(transport, "short_command", lambda *_args, **_kwargs: next(values))
    log = module("test_ci_log").RunLog(__import__("io").StringIO())
    assert not transport.stop_owned_pod(Path("/opt/runpod-run"), "rr-host-3d-gate-123", Path("/tmp"), log)


def test_remote_source_mismatch_blocks_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    remote = module("test_runpod_remote")
    calls: list[list[str]] = []
    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "wrong-tree\n", "")
    monkeypatch.setattr(remote.subprocess, "run", run)
    monkeypatch.setenv("RUNPOD_RUN", "1")
    monkeypatch.setenv("RUNPOD_RUN_SYNC_DIRS", str(tmp_path))
    assert remote.run_gate(tmp_path, "a" * 40, "b" * 40, "c" * 64) == 2
    assert all("tests/run_gate.py" not in command for command in calls)


def test_remote_executes_whole_gate_and_preserves_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    remote = module("test_runpod_remote")
    calls: list[list[str]] = []
    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[-1] == "tests/run_gate.py":
            return subprocess.CompletedProcess(command, 7, "", "")
        output = "b" * 40 + "\n" if command[1] == "rev-parse" else ""
        return subprocess.CompletedProcess(command, 0, output, "")
    monkeypatch.setattr(remote.subprocess, "run", run)
    monkeypatch.setenv("RUNPOD_RUN", "1")
    monkeypatch.setenv("RUNPOD_RUN_SYNC_DIRS", str(tmp_path))
    assert remote.run_gate(tmp_path, "a" * 40, "b" * 40, "c" * 64) == 7
    assert [sys.executable, "tests/run_gate.py"] in calls


def test_remote_never_runs_full_gate_outside_native_pod(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    remote = module("test_runpod_remote")
    monkeypatch.delenv("RUNPOD_RUN", raising=False)
    monkeypatch.delenv("RUNPOD_RUN_SYNC_DIRS", raising=False)
    monkeypatch.setattr(remote.subprocess, "run", lambda *_a, **_k: pytest.fail("No command outside native pod"))
    assert remote.run_gate(tmp_path, "a" * 40, "b" * 40, "c" * 64) == 2


def test_remote_source_check_rejects_new_imports_but_allows_ignored_cache(source: Path) -> None:
    remote = module("test_runpod_remote")
    (source / ".gitignore").write_text(".cache/\n")
    git(source, "add", ".gitignore")
    git(source, "commit", "--quiet", "-m", "ignore fixture cache")
    tree = git(source, "rev-parse", "HEAD^{tree}")
    (source / ".cache").mkdir()
    (source / ".cache" / "result").write_text("ignored")
    assert remote._source_matches(source, tree)
    (source / "subprocess.py").write_text("unexpected import shadow")
    assert not remote._source_matches(source, tree)


def test_native_tool_cannot_resolve_inside_the_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    gate = module("test_runpod")
    fake = tmp_path / "runpod-run"
    fake.write_text("not the native runner")
    monkeypatch.setattr(gate.shutil, "which", lambda _name: str(fake))
    with pytest.raises(RuntimeError, match="outside"):
        gate.native_runner(tmp_path)


def test_cleanup_empty_native_status_is_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = module("test_runpod_transport")
    monkeypatch.setattr(transport, "short_command", lambda *_args, **_kwargs: (0, ""))
    log = module("test_ci_log").RunLog(__import__("io").StringIO())
    assert not transport.stop_owned_pod(Path("/opt/runpod-run"), "rr-host-3d-gate-123", Path("/tmp"), log)


def test_completion_record_must_match_exact_source_and_native_exit() -> None:
    gate = module("test_runpod")
    capture = module("test_snapshot")
    snap = capture.Snapshot("staged", "a" * 40, "b" * 40, "c" * 64, "d" * 40, b"patch")
    import json

    receipt = {"base_sha": snap.base_sha, "tree": snap.expected_tree, "patch_sha256": snap.patch_sha256,
               "phase": "finish", "exit_code": 0}
    output = "3D_RUNPOD_GATE " + json.dumps(receipt)
    assert gate._completed(output, snap, 0)
    assert not gate._completed(output, snap, 7)
    assert not gate._completed("native command exited zero", snap, 0)
    receipt["tree"] = "e" * 40
    assert not gate._completed("3D_RUNPOD_GATE " + json.dumps(receipt), snap, 0)


def test_spontaneous_native_signal_exit_preserves_shell_status(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import io
    import signal
    from types import SimpleNamespace

    transport = module("test_runpod_transport")
    process = SimpleNamespace(stdout=io.BytesIO(), returncode=-signal.SIGTERM,
                              wait=lambda **kwargs: -signal.SIGTERM)
    monkeypatch.setattr(transport.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(transport, "_read_output", lambda *args: (None, "native process stopped"))
    log = module("test_ci_log").RunLog(io.StringIO())
    code, output = transport.run_native(["native"], cwd=tmp_path, log=log, timeout=1)
    assert code == 128 + signal.SIGTERM and output == "native process stopped"
