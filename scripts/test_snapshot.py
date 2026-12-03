"""Immutable Git snapshots for CI transport; no commits, refs, or source-index writes."""
from __future__ import annotations

import contextlib
import hashlib
import os
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal

Mode = Literal["staged", "worktree"]
MAX_PATCH_BYTES = 8 * 1024 * 1024
GIT_TIMEOUT = 30.0
_REPO_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_INDEX_FILE", "GIT_PREFIX",
    "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE", "GIT_NAMESPACE", "GIT_SHALLOW_FILE",
)


class SnapshotError(RuntimeError):
    """The selected source cannot be captured without ambiguity."""


@dataclass(frozen=True)
class SnapshotIdentity:
    mode: Mode
    base_sha: str
    expected_tree: str
    patch_sha256: str
    patch_blob_sha: str


@dataclass(frozen=True)
class Snapshot:
    mode: Mode
    base_sha: str
    expected_tree: str
    patch_sha256: str
    patch_blob_sha: str
    patch_bytes: bytes = field(repr=False)

    @property
    def identity(self) -> SnapshotIdentity:
        return SnapshotIdentity(
            self.mode, self.base_sha, self.expected_tree, self.patch_sha256, self.patch_blob_sha,
        )


class _Git:
    def __init__(self, repo: Path, index: Path, check: Callable[[], None] | None = None) -> None:
        self.repo, self.index = repo, index
        self.check = check or (lambda: None)
        self.env = {key: value for key, value in os.environ.items() if key not in _REPO_ENV}
        self.env.update(GIT_INDEX_FILE=str(index), GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")

    @staticmethod
    def command(*args: str) -> list[str]:
        # A per-invocation format choice, not a change to the repository's configuration.
        return ["git", "-c", "core.splitIndex=false", "--literal-pathspecs", *args]

    def run(self, *args: str, data: bytes | None = None) -> bytes:
        self.check()
        try:
            result = subprocess.run(
                self.command(*args), cwd=self.repo, env=self.env, input=data,
                capture_output=True, timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.check()
            raise SnapshotError(f"Git snapshot operation failed: {type(exc).__name__}") from exc
        if self.index.exists():
            self.index.chmod(0o600)
        self.check()
        if result.returncode:
            detail = result.stderr[:600].decode("utf-8", errors="replace").strip()
            raise SnapshotError(f"Git {args[0]} failed ({result.returncode}): {detail}")
        return result.stdout

    def text(self, *args: str) -> str:
        return self.run(*args).decode("utf-8").strip()


def validate_repository(git: _Git) -> None:
    """Bind routing to the expected checkout while retaining Git's selected index."""
    root = Path(git.text("rev-parse", "--show-toplevel")).resolve()
    if root != git.repo:
        raise SnapshotError("Git repository routing does not match the expected source root.")
    routes = {
        "GIT_WORK_TREE": root,
        "GIT_DIR": Path(git.text("rev-parse", "--absolute-git-dir")).resolve(),
        "GIT_COMMON_DIR": Path(git.text("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve(),
    }
    for name, expected in routes.items():
        supplied = os.environ.get(name)
        if supplied and Path(supplied).resolve() != expected:
            raise SnapshotError(f"{name} requests foreign repository routing; refusing source capture.")
    permitted = {*routes, "GIT_INDEX_FILE", "GIT_PREFIX"}
    if any(os.environ.get(name) for name in _REPO_ENV if name not in permitted):
        raise SnapshotError("Unsupported Git repository routing variables are set.")


def _copy_index(git: _Git) -> None:
    directory = Path(git.text("rev-parse", "--absolute-git-dir"))
    selected = os.environ.get("GIT_INDEX_FILE")
    original = Path(selected) if selected else directory / "index"
    if not original.is_absolute():
        original = git.repo / original
    try:
        descriptor = os.open(git.index, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output, original.open("rb") as source:
            shutil.copyfileobj(source, output)
    except OSError as exc:
        raise SnapshotError(f"Cannot copy the source index: {exc.strerror}") from exc
    # The copied split index still resolves sharedindex.* in the source Git directory.
    # Materialize it privately before any later update; never change core.splitIndex.
    git.run("update-index", "--no-split-index")
    if git.run("ls-files", "--unmerged", "-z"):
        raise SnapshotError("The source index has unmerged entries; resolve them before CI.")


def _remaining(deadline: float, check: Callable[[], None]) -> float:
    check()
    available = deadline - time.monotonic()
    if available <= 0:
        raise SnapshotError("Git binary diff deadline exceeded.")
    return min(0.1, available)


def _read_patch(process: subprocess.Popen[bytes], maximum: int, deadline: float,
                check: Callable[[], None]) -> bytes:
    assert process.stdout is not None
    descriptor = process.stdout.fileno()
    os.set_blocking(descriptor, False)
    patch = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            delay = _remaining(deadline, check)
            if not selector.select(delay):
                continue
            try:
                chunk = os.read(descriptor, min(65536, maximum + 1 - len(patch)))
            except (BlockingIOError, InterruptedError):
                continue
            if not chunk:
                return bytes(patch)
            patch.extend(chunk)
            if len(patch) > maximum:
                raise SnapshotError(f"Binary patch exceeds the {maximum}-byte limit.")


def _wait_diff(process: subprocess.Popen[bytes], deadline: float,
               check: Callable[[], None]) -> int:
    while True:
        delay = _remaining(deadline, check)
        try:
            code = process.wait(timeout=delay)
        except subprocess.TimeoutExpired:
            continue
        check()
        return code


def _stop_diff_group(process: subprocess.Popen[bytes]) -> None:
    # Do not poll/reap first: the unreaped leader pins the original group ID.
    # A successful _wait_diff has already reaped it, so never signal that stale ID.
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


def _close_diff(process: subprocess.Popen[bytes]) -> None:
    try:
        try:
            _stop_diff_group(process)
        finally:
            try:
                process.wait(timeout=5)
            finally:
                if process.stdout is not None:
                    process.stdout.close()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SnapshotError(
            f"Git diff group cleanup failed ({type(exc).__name__}); process termination is unverified.",
        ) from exc


def _collect_diff(git: _Git, command: list[str], errors: BinaryIO, maximum: int) -> tuple[bytes, int]:
    deadline = time.monotonic() + GIT_TIMEOUT
    process = subprocess.Popen(
        command, cwd=git.repo, env=git.env, stdout=subprocess.PIPE, stderr=errors,
        start_new_session=True,
    )
    try:
        patch = _read_patch(process, maximum, deadline, git.check)
        return patch, _wait_diff(process, deadline, git.check)
    finally:
        _close_diff(process)


def _binary_patch(git: _Git, base: str, maximum: int) -> bytes:
    command = git.command(
        "diff", "--cached", "--binary", "--full-index", "--no-ext-diff",
        "--no-textconv", "--no-renames", "--no-color", "--src-prefix=a/",
        "--dst-prefix=b/", "--submodule=short", "--no-relative", base, "--",
    )
    with tempfile.TemporaryFile(dir=git.index.parent) as errors:
        try:
            patch, code = _collect_diff(git, command, errors, maximum)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SnapshotError(f"Git binary diff failed: {type(exc).__name__}") from exc
        if code:
            errors.seek(0)
            detail = errors.read(600).decode("utf-8", errors="replace").strip()
            raise SnapshotError(f"Git binary diff failed ({code}): {detail}")
    return patch


def _capture(git: _Git, mode: Mode, maximum: int) -> Snapshot:
    validate_repository(git)
    base = git.text("rev-parse", "--verify", "HEAD^{commit}")
    _copy_index(git)
    if mode == "worktree":
        git.run("add", "--update")
    tree = git.text("write-tree")
    patch = _binary_patch(git, base, maximum)
    if git.text("rev-parse", "--verify", "HEAD^{commit}") != base:
        raise SnapshotError("HEAD changed while the snapshot was captured; retry explicitly.")
    blob = git.run("hash-object", "--stdin", data=patch).decode("ascii").strip()
    return Snapshot(mode, base, tree, hashlib.sha256(patch).hexdigest(), blob, patch)


def capture_snapshot(
    repo: Path, *, mode: Mode = "worktree", scratch_dir: Path,
    max_patch_bytes: int = MAX_PATCH_BYTES, check: Callable[[], None] | None = None,
) -> Snapshot:
    """Capture exactly the chosen mode without publishing or approving anything.

    Worktree mode refreshes paths already selected in the source index; new files
    must be staged deliberately. Staged mode copies the selected index unchanged,
    including an explicit hook GIT_INDEX_FILE.
    All Git operations receive a private index; the source index is only read.
    """
    if mode not in ("staged", "worktree"):
        raise SnapshotError(f"Unknown snapshot mode: {mode}")
    if max_patch_bytes < 1:
        raise SnapshotError("The binary patch size limit must be positive.")
    repo, scratch_dir = repo.resolve(), scratch_dir.resolve()
    if scratch_dir.is_relative_to(repo):
        raise SnapshotError("Snapshot scratch must be outside the source working tree.")
    scratch_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="3d-ci-snapshot-", dir=scratch_dir) as temporary:
        return _capture(_Git(repo, Path(temporary) / "index", check), mode, max_patch_bytes)


def current_identity(
    repo: Path, *, mode: Mode = "worktree", scratch_dir: Path,
    max_patch_bytes: int = MAX_PATCH_BYTES, check: Callable[[], None] | None = None,
) -> SnapshotIdentity:
    """Re-evaluate the same source mode before accepting a bound CI result."""
    return capture_snapshot(
        repo, mode=mode, scratch_dir=scratch_dir, max_patch_bytes=max_patch_bytes, check=check,
    ).identity
