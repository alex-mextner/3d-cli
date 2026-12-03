"""Materialize one selected Git tree without committing or changing the source index."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from test_snapshot import Snapshot, SnapshotError, _Git


def clean_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _export_git(destination: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-c", "core.autocrlf=false", *args], cwd=destination,
            env=clean_environment(), capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SnapshotError(f"Export Git operation failed: {type(exc).__name__}") from exc
    if result.returncode:
        raise SnapshotError(f"Export Git {args[0]} failed: {result.stderr[:600].strip()}")
    return result.stdout.strip()


def export_tree(repo: Path, snapshot: Snapshot, destination: Path) -> None:
    """Create a private checkout containing only captured paths; never reuse a directory."""
    repo, destination = repo.resolve(), destination.resolve()
    if destination.is_relative_to(repo) or repo.is_relative_to(destination):
        raise SnapshotError("Export directory must be outside the source repository.")
    try:
        destination.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise SnapshotError(f"Snapshot export already exists: {destination}; reconcile its owner first.") from exc
    try:
        with tempfile.TemporaryDirectory(prefix="export-index-", dir=destination.parent) as temporary:
            git = _Git(repo, Path(temporary) / "index")
            git.run("read-tree", snapshot.expected_tree)
            git.run("checkout-index", "--all", f"--prefix={destination}/")
        _export_git(destination, "init", "--quiet")
        _export_git(destination, "add", "--force", "--all")
        if _export_git(destination, "write-tree") != snapshot.expected_tree:
            raise SnapshotError("Materialized checkout differs from the selected Git tree.")
        ignored = _export_git(destination, "ls-files", "--cached", "--ignored", "--exclude-standard")
        if ignored:
            raise SnapshotError("The native runner excludes tracked ignored paths; remove that ambiguity before testing.")
    except BaseException:
        # This invocation created this exact directory above; never clean a pre-existing export.
        shutil.rmtree(destination)
        raise
