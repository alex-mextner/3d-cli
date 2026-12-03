"""Real Git snapshots never alter the source index, worktree, commits, or refs."""
from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from test_install_dev_hooks import _git_env

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def snapshot(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    path = ROOT / "scripts/test_snapshot.py"
    assert path.is_file(), "CI requires an isolated source snapshot helper"
    spec = importlib.util.spec_from_file_location("ci_snapshot_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def git(repo: Path, *args: str, data: bytes | None = None, **kwargs: Any) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=repo, input=data, capture_output=True, check=True, **kwargs,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # No host hooks or repository-routing env can reach these disposable Git fixtures.
    clean = _git_env(tmp_path / "home")
    for name in os.environ.keys() - clean.keys():
        monkeypatch.delenv(name)
    for name, value in clean.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Snapshot test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "snapshot@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Snapshot test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "snapshot@example.invalid")
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "--template=")
    (path / "file.txt").write_text("base\n")
    (path / "delete.txt").write_text("remove me\n")
    (path / "binary.dat").write_bytes(b"\x00base\xff")
    (path / ".gitignore").write_text("*.ignored\n")
    git(path, "add", "--all")
    git(path, "commit", "-m", "isolated snapshot fixture")
    return path


def index_bytes(repo: Path) -> bytes:
    path = Path(git(repo, "rev-parse", "--git-path", "index").decode().strip())
    return (path if path.is_absolute() else repo / path).read_bytes()


def capture(snapshot: ModuleType, repo: Path, tmp_path: Path, mode: str, **kwargs: Any) -> Any:
    scratch = tmp_path / "private"
    scratch.mkdir(exist_ok=True)
    before_index = index_bytes(repo)
    before_head = git(repo, "rev-parse", "HEAD")
    before_refs = git(repo, "show-ref")
    try:
        return snapshot.capture_snapshot(repo, mode=mode, scratch_dir=scratch, **kwargs)
    finally:
        assert index_bytes(repo) == before_index
        assert git(repo, "rev-parse", "HEAD") == before_head
        assert git(repo, "show-ref") == before_refs
        assert not list(scratch.iterdir()), "owned private index and patch scratch must be removed"


def test_staged_snapshot_excludes_later_edits_and_untracked_files(
    snapshot: ModuleType, repo: Path, tmp_path: Path,
) -> None:
    (repo / "file.txt").write_text("staged version\n")
    git(repo, "add", "file.txt")
    (repo / "file.txt").write_text("later worktree version\n")
    (repo / "new.txt").write_text("untracked version\n")

    result = capture(snapshot, repo, tmp_path, "staged")
    assert b"+staged version" in result.patch_bytes
    assert b"later worktree version" not in result.patch_bytes
    assert b"untracked version" not in result.patch_bytes
    assert result.base_sha == git(repo, "rev-parse", "HEAD").decode().strip()
    assert result.patch_sha256 == hashlib.sha256(result.patch_bytes).hexdigest()
    assert result.patch_blob_sha == git(repo, "hash-object", "--stdin", data=result.patch_bytes).decode().strip()
    assert (repo / "file.txt").read_text() == "later worktree version\n"


def test_worktree_snapshot_roundtrips_binary_modes_deletion_and_selected_new_files(
    snapshot: ModuleType, repo: Path, tmp_path: Path,
) -> None:
    (repo / "file.txt").write_text("staged version\n")
    git(repo, "add", "file.txt")
    (repo / "file.txt").write_text("current worktree\n")
    (repo / "binary.dat").write_bytes(b"\x00changed\xfe")
    (repo / "delete.txt").unlink()
    (repo / "new.txt").write_text("new content\n")
    (repo / "private.ignored").write_text("must not be published\n")
    executable = repo / "run.sh"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    (repo / "link").symlink_to("new.txt")
    git(repo, "add", "new.txt", "run.sh", "link")

    result = capture(snapshot, repo, tmp_path, "worktree")
    assert b"+current worktree" in result.patch_bytes and b"+new content" in result.patch_bytes
    assert b"must not be published" not in result.patch_bytes
    assert b"GIT binary patch" in result.patch_bytes
    assert b"new file mode 100755" in result.patch_bytes
    assert b"new file mode 120000" in result.patch_bytes
    private_index = tmp_path / "roundtrip.index"
    env = dict(os.environ, GIT_INDEX_FILE=str(private_index))
    git(repo, "read-tree", result.base_sha, env=env)
    git(repo, "apply", "--cached", "--binary", "-", data=result.patch_bytes, env=env)
    assert git(repo, "write-tree", env=env).decode().strip() == result.expected_tree


@pytest.mark.parametrize("mode", ["staged", "worktree"])
def test_identity_detects_changes_in_the_selected_mode(
    snapshot: ModuleType, repo: Path, tmp_path: Path, mode: str,
) -> None:
    first = capture(snapshot, repo, tmp_path, mode)
    (repo / "file.txt").write_text("new worktree content\n")
    second = capture(snapshot, repo, tmp_path, mode)
    assert (first.identity == second.identity) is (mode == "staged")
    git(repo, "add", "file.txt")
    third = capture(snapshot, repo, tmp_path, mode)
    assert first.identity != third.identity
    assert snapshot.current_identity(
        repo, mode=mode, scratch_dir=tmp_path / "private",
    ) == third.identity


@pytest.mark.parametrize("mode", ["staged", "worktree"])
def test_unmerged_index_is_rejected_without_touching_it(
    snapshot: ModuleType, repo: Path, tmp_path: Path, mode: str,
) -> None:
    blob = git(repo, "rev-parse", "HEAD:file.txt").decode().strip()
    records = "".join(f"100644 {blob} {stage}\tfile.txt\n" for stage in (1, 2, 3))
    git(repo, "update-index", "--index-info", data=records.encode())
    with pytest.raises(snapshot.SnapshotError, match="unmerged"):
        capture(snapshot, repo, tmp_path, mode)


def test_oversized_patch_is_rejected_and_scratch_is_removed(
    snapshot: ModuleType, repo: Path, tmp_path: Path,
) -> None:
    (repo / "file.txt").write_text("too large for the chosen limit\n")
    with pytest.raises(snapshot.SnapshotError, match="limit"):
        capture(snapshot, repo, tmp_path, "worktree", max_patch_bytes=16)


@pytest.mark.parametrize("mode", ["staged", "worktree"])
def test_split_index_keeps_original_index_shared_files_and_config(
    snapshot: ModuleType, repo: Path, tmp_path: Path, mode: str,
) -> None:
    git(repo, "config", "core.splitIndex", "true")
    git(repo, "update-index", "--split-index")
    (repo / "file.txt").write_text("split index change\n")
    git(repo, "add", "file.txt")
    shared_before = {p.name: p.read_bytes() for p in (repo / ".git").glob("sharedindex.*")}
    assert shared_before

    result = capture(snapshot, repo, tmp_path, mode)
    assert b"split index change" in result.patch_bytes
    assert git(repo, "config", "--get", "core.splitIndex").strip() == b"true"
    assert {p.name: p.read_bytes() for p in (repo / ".git").glob("sharedindex.*")} == shared_before


def test_linked_worktree_snapshot_uses_its_own_index(
    snapshot: ModuleType, repo: Path, tmp_path: Path,
) -> None:
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-b", "fixture-linked", str(linked))
    (linked / "file.txt").write_text("linked staged change\n")
    git(linked, "add", "file.txt")
    main_index = index_bytes(repo)
    result = capture(snapshot, linked, tmp_path, "staged")
    assert b"linked staged change" in result.patch_bytes
    assert index_bytes(repo) == main_index


@pytest.mark.parametrize("relative", [False, True])
def test_explicit_hook_index_is_copied_without_changing_default_index(
    snapshot: ModuleType, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    relative: bool,
) -> None:
    default = index_bytes(repo)
    hook_index = repo / ".git/next-index" if relative else tmp_path / "hook.index"
    hook_index.write_bytes(default)
    (repo / "file.txt").write_text("selected hook index\n")
    monkeypatch.chdir(repo)
    selected_path = str(hook_index.relative_to(repo)) if relative else str(hook_index)
    monkeypatch.setenv("GIT_INDEX_FILE", selected_path)
    git(repo, "add", "file.txt")
    (repo / "file.txt").write_text("later uncommitted edit\n")

    result = capture(snapshot, repo, tmp_path, "staged")
    assert b"+selected hook index" in result.patch_bytes
    assert b"later uncommitted edit" not in result.patch_bytes
    monkeypatch.delenv("GIT_INDEX_FILE")
    assert index_bytes(repo) == default


def test_corrupt_source_index_fails_without_rewriting_it(
    snapshot: ModuleType, repo: Path, tmp_path: Path,
) -> None:
    (repo / ".git/index").write_bytes(b"invalid index fixture")
    with pytest.raises(snapshot.SnapshotError, match="Git update-index failed"):
        capture(snapshot, repo, tmp_path, "staged")


def test_every_git_child_uses_private_index_and_private_directory(
    snapshot: ModuleType, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scratch = tmp_path / "private"
    scratch.mkdir()
    before = index_bytes(repo)
    real_popen = snapshot.subprocess.Popen
    seen: list[str] = []

    def private_child(*args: Any, **kwargs: Any) -> Any:
        path = Path(kwargs["env"]["GIT_INDEX_FILE"])
        seen.append(str(path))
        assert path.is_relative_to(scratch)
        assert path.parent.stat().st_mode & 0o777 == 0o700
        if path.exists():
            assert path.stat().st_mode & 0o777 == 0o600
        return real_popen(*args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(snapshot.subprocess, "Popen", private_child)
        snapshot.capture_snapshot(repo, mode="worktree", scratch_dir=scratch)
    assert seen and len(set(seen)) == 1
    assert index_bytes(repo) == before and not list(scratch.iterdir())


def test_manual_snapshot_includes_staged_new_paths_but_leaves_unselected_files(
    snapshot: ModuleType, repo: Path, tmp_path: Path,
) -> None:
    (repo / "file.txt").write_text("current tracked source\n")
    (repo / "selected.txt").write_text("selected new source\n")
    git(repo, "add", "selected.txt")
    (repo / "unselected.txt").write_text("unselected local content\n")
    result = capture(snapshot, repo, tmp_path, "worktree")
    assert b"+current tracked source" in result.patch_bytes
    assert b"+selected new source" in result.patch_bytes
    assert b"unselected local content" not in result.patch_bytes


def test_snapshot_diff_ignores_display_prefix_and_color_settings(
    snapshot: ModuleType, repo: Path, tmp_path: Path,
) -> None:
    (repo / "file.txt").write_text("deterministic changed source\n")
    git(repo, "config", "diff.noprefix", "true")
    git(repo, "config", "color.diff", "always")
    result = capture(snapshot, repo, tmp_path, "worktree")
    assert result.patch_bytes.startswith(b"diff --git a/file.txt b/file.txt\n")
    assert b"\x1b" not in result.patch_bytes
    private_index = tmp_path / "configured-roundtrip.index"
    env = dict(os.environ, GIT_INDEX_FILE=str(private_index))
    git(repo, "read-tree", result.base_sha, env=env)
    git(repo, "apply", "--cached", "--binary", "-", data=result.patch_bytes, env=env)
    assert git(repo, "write-tree", env=env).decode().strip() == result.expected_tree


@pytest.mark.parametrize("name", ["GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"])
def test_foreign_repository_routing_is_refused_instead_of_silently_ignored(
    snapshot: ModuleType, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    # Only the expected disposable repository is touched; the foreign path is absent.
    monkeypatch.setenv(name, str(tmp_path / "not-the-source-repository"))
    with pytest.raises(snapshot.SnapshotError, match="routing"):
        snapshot.capture_snapshot(repo, mode="staged", scratch_dir=tmp_path / "private")


def test_snapshot_fixture_applies_git_environment_removals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_NAMESPACE", "inherited-test-namespace")
    seen = []

    def isolated_git(*_args: Any, **_kwargs: Any) -> bytes:
        assert os.environ.get("GIT_NAMESPACE") is None
        seen.append(True)
        return b""

    monkeypatch.setattr(sys.modules[__name__], "git", isolated_git)
    repo.__wrapped__(tmp_path, monkeypatch)
    assert seen


@pytest.mark.parametrize("interrupted", [False, True])
def test_diff_wait_deadline_and_cancellation_kill_and_reap_without_blocking_read(
    snapshot: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool,
) -> None:
    from types import SimpleNamespace

    clock = [0.0]
    calls = []

    class Interrupted(RuntimeError):
        pass

    class Stream:
        def fileno(self) -> int:
            return 12

        def read(self, _count: int) -> bytes:
            pytest.fail("diff output must not enter an unbounded buffered read")

        def close(self) -> None:
            calls.append("close")

    class Process:
        pid = 12345
        stdout = Stream()
        returncode = None

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            pass

        def kill(self) -> None:
            calls.append("kill")
            self.returncode = -9

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, **_kwargs: Any) -> int:
            calls.append("wait")
            assert self.returncode is not None
            return self.returncode

    class Selector:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            pass

        def register(self, *_args: Any) -> None:
            pass

        def select(self, _timeout: float) -> list[Any]:
            clock[0] = 31.0
            return []

    def check() -> None:
        if interrupted:
            raise Interrupted("source capture interrupted")

    process = Process()

    def start(*_args: Any, **kwargs: Any) -> Process:
        assert kwargs["start_new_session"] is True
        return process

    monkeypatch.setattr(snapshot.subprocess, "Popen", start)
    monkeypatch.setattr(snapshot.os, "killpg", lambda *_args: process.kill())
    monkeypatch.setattr(snapshot, "time", SimpleNamespace(monotonic=lambda: clock[0]), raising=False)
    monkeypatch.setattr(snapshot, "selectors", SimpleNamespace(
        EVENT_READ=1, DefaultSelector=Selector,
    ), raising=False)
    monkeypatch.setattr(snapshot.os, "set_blocking", lambda *_args: None)
    selected = snapshot._Git(tmp_path, tmp_path / "private.index")
    selected.check = check
    expected = Interrupted if interrupted else snapshot.SnapshotError
    with pytest.raises(expected, match="interrupted|deadline|timed out"):
        snapshot._binary_patch(selected, "a" * 40, 64)
    assert calls == ["kill", "wait", "close"]


@pytest.mark.parametrize("leader_exits", [False, True])
def test_actual_stalled_diff_group_is_stopped_ci_only(
    snapshot: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leader_exits: bool,
) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.skip("the actual stalled-child probe runs only in genuine PR Actions")
    import contextlib
    import signal
    import time

    selected = snapshot._Git(tmp_path, tmp_path / "private.index")
    marker = tmp_path / "helper.pid"
    script = "import time; time.sleep(30)"
    if leader_exits:
        script = (
            "import os, pathlib, time\n"
            "child = os.fork()\n"
            "if child:\n"
            f" pathlib.Path({str(marker)!r}).write_text(str(child))\n"
            " os._exit(0)\n"
            "time.sleep(30)\n"
        )
    monkeypatch.setattr(selected, "command", lambda *_a: [sys.executable, "-B", "-c", script])
    monkeypatch.setattr(snapshot, "GIT_TIMEOUT", 1.0)
    started = []
    popen = snapshot.subprocess.Popen

    def child(*args: Any, **kwargs: Any) -> Any:
        process = popen(*args, **kwargs)
        started.append(process)
        return process

    monkeypatch.setattr(snapshot.subprocess, "Popen", child)
    try:
        with pytest.raises(snapshot.SnapshotError, match="deadline|timed out"):
            snapshot._binary_patch(selected, "a" * 40, 64)
        assert len(started) == 1 and started[0].poll() is not None
        if leader_exits:
            helper = int(marker.read_text())
            deadline = time.monotonic() + 2
            while _ci_process_is_live(helper) and time.monotonic() < deadline:
                time.sleep(0.02)
            assert not _ci_process_is_live(helper), "the same-group helper retained stdout after cleanup"
    finally:
        if leader_exits and marker.exists() and started:
            with contextlib.suppress(ProcessLookupError):
                helper = int(marker.read_text())
                if os.getpgid(helper) == started[0].pid:
                    os.kill(helper, signal.SIGKILL)


def _ci_process_is_live(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split()[2]
    except FileNotFoundError:
        return False
    return state != "Z"


@pytest.mark.parametrize("leader_state", ["running", "exited-unreaped", "reaped"])
def test_diff_cleanup_signals_owned_group_before_reaping_leader(
    snapshot: ModuleType, monkeypatch: pytest.MonkeyPatch, leader_state: str,
) -> None:
    import signal
    from types import SimpleNamespace

    calls = []

    class Process:
        pid = 12345
        returncode = 0 if leader_state == "reaped" else None
        stdout = SimpleNamespace(close=lambda: calls.append("close"))

        def poll(self) -> int | None:
            calls.append("poll")
            if leader_state == "exited-unreaped":
                self.returncode = 0
            return self.returncode

        def kill(self) -> None:
            calls.append("leader-kill")
            self.returncode = -9

        def wait(self, *, timeout: float) -> int:
            assert timeout == 5
            calls.append("wait")
            self.returncode = 0
            return self.returncode

    process = Process()

    def stop_group(pgid: int, signum: int) -> None:
        assert pgid == process.pid and signum == signal.SIGKILL
        assert process.returncode is None and not calls
        calls.append("group-kill")

    monkeypatch.setattr(snapshot.os, "killpg", stop_group)
    snapshot._close_diff(process)
    expected = ["wait", "close"] if leader_state == "reaped" else ["group-kill", "wait", "close"]
    assert [call for call in calls if call != "poll"] == expected
