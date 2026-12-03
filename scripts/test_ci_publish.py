"""Scan the immutable private index before publishing its source-only binary patch."""
from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from test_ci_log import RunLog
from test_ci_provider import ProviderError, decode, execute
from test_ci_receipt import SOURCE_REPO, EvidenceError, object_value
from test_ci_store import GateError
from test_snapshot import MAX_PATCH_BYTES, Snapshot, _Git, validate_repository


def _scan_policy(git: _Git, snapshot: Snapshot) -> None:
    for name in (".gitleaks.toml", ".gitleaksignore"):
        tracked = git.run("ls-tree", snapshot.expected_tree, "--", name)
        selected = git.run("show", f"{snapshot.expected_tree}:{name}") if tracked else None
        actual = (git.repo / name).read_bytes() if (git.repo / name).is_file() else None
        if selected != actual:
            raise GateError(f"{name} differs from the selected snapshot; align the scan policy first.")


def _check_scan_source(git: _Git, snapshot: Snapshot) -> None:
    if git.text("rev-parse", "--verify", "HEAD^{commit}") != snapshot.base_sha:
        raise GateError("HEAD changed before the secret scan; capture the source again.")
    if git.text("write-tree") != snapshot.expected_tree:
        raise GateError("The private secret-scan index does not match the captured tree.")


def _blob_id(git: _Git, path: str) -> str:
    entries = git.run("ls-files", "--stage", "-z", "--", path).split(b"\0")
    fields = entries[0].split(b"\t", 1)[0].split()
    if len(entries) != 2 or entries[1] or len(fields) != 3:
        raise GateError("Selected source has ambiguous index entries.")
    if fields[0] not in {b"100644", b"100755", b"120000"} or fields[2] != b"0":
        raise GateError("Only ordinary text files and text symlinks can be published.")
    return fields[1].decode("ascii")


def _text_blob(git: _Git, path: str, remaining: int) -> int:
    digest = _blob_id(git, path)
    selected = git.run("check-attr", "--cached", "-z", "diff", "--", path)
    working = git.run("check-attr", "-z", "diff", "--", path)
    attributes = selected.split(b"\0")
    if selected != working or len(attributes) != 4 or attributes[2] not in {b"unspecified", b"set"}:
        raise GateError("Different, binary or custom diff attributes cannot prove public text-scan coverage.")
    size = int(git.text("cat-file", "-s", digest))
    if size > remaining:
        raise GateError("Changed text blobs exceed the bounded public-snapshot scan limit.")
    data = git.run("cat-file", "blob", digest)
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GateError("Changed binary/non-UTF-8 content cannot be published by this text-only gate.") from exc
    if any(value < 32 and value not in (9, 10, 13) or value == 127 for value in data):
        raise GateError("Changed binary/control-byte content cannot be published by this text-only gate.")
    return len(data)


def _public_text_only(git: _Git, snapshot: Snapshot) -> None:
    if b"\nGIT binary patch\n" in snapshot.patch_bytes:
        raise GateError("Binary changes are not supported by this public text-only snapshot gate.")
    if os.environ.get("GIT_EXTERNAL_DIFF") or git.text("config", "--get", "--default", "", "diff.external"):
        raise GateError("External diff settings cannot prove the normal secret scanner's coverage.")
    paths = git.run(
        "diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff",
        "--no-textconv", "--no-color", "--no-relative", "--diff-filter=ACMRT",
        "-z", snapshot.base_sha, "--",
    ).split(b"\0")
    remaining = MAX_PATCH_BYTES
    for raw_path in filter(None, paths):
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GateError("Public snapshot paths must be UTF-8 text.") from exc
        remaining -= _text_blob(git, path, remaining)


def scan_snapshot(repo: Path, snapshot: Snapshot, scratch_dir: Path, log: RunLog) -> None:
    config = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    hook = config / "git" / "global-hooks.d" / "pre-commit" / "10-secret-scan"
    if not hook.is_file() or not os.access(hook, os.X_OK) or not shutil.which("gitleaks"):
        raise GateError("The installed secret-scan hook and gitleaks are required before source publication.")
    scratch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="3d-ci-scan-", dir=scratch_dir) as temporary:
        git = _Git(repo, Path(temporary) / "index")
        validate_repository(git)
        git.run("read-tree", snapshot.expected_tree)
        _check_scan_source(git, snapshot)
        _scan_policy(git, snapshot)
        _public_text_only(git, snapshot)
        log.record("scan", "Running the installed secret scanner on the exact private snapshot index.")
        result = subprocess.run(
            [str(hook)], cwd=repo, env=git.env, capture_output=True,
            encoding="utf-8", errors="replace", timeout=120, check=False, start_new_session=True,
        )
        if result.stdout or result.stderr:
            log.output(result.stdout + result.stderr)
        log.record("scan", f"Installed secret scanner exited {result.returncode}.")
        if result.returncode:
            raise GateError("The installed secret scanner refused the snapshot.", result.returncode)
        _check_scan_source(git, snapshot)
        _scan_policy(git, snapshot)
    if log.failed:
        raise GateError("The private log is unavailable; no source was published.")


def _github(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    command = ["gh", "api", "--hostname", "github.com", path]
    if payload is not None:
        command.extend(["--method", "POST", "--input", "-"])
    result = execute(command, payload)
    if result.returncode:
        raise GateError(f"GitHub source transport failed (exit {result.returncode}); no CI dispatch was retried.")
    return object_value(decode(result.stdout), "GitHub source transport")


def _public_base(snapshot: Snapshot) -> None:
    try:
        base = _github(f"repos/{SOURCE_REPO}/git/commits/{snapshot.base_sha}")
    except (GateError, ProviderError, EvidenceError) as exc:
        raise GateError(
            "Cannot verify the public base commit. Publish already-reviewed parent commits "
            f"to {SOURCE_REPO} through the normal workflow and verify GitHub access; "
            "no source blob or CI request was submitted."
        ) from exc
    if base.get("sha") != snapshot.base_sha:
        raise GateError("The base commit is not available in the fixed public repository; no source was uploaded.")


def publish_snapshot(snapshot: Snapshot, log: RunLog) -> None:
    _public_base(snapshot)
    result = _github(
        f"repos/{SOURCE_REPO}/git/blobs",
        {"encoding": "base64", "content": base64.b64encode(snapshot.patch_bytes).decode("ascii")},
    )
    if result.get("sha") != snapshot.patch_blob_sha:
        raise GateError("GitHub returned a different immutable patch blob.")
    log.record("publish", f"Immutable source patch blob {snapshot.patch_blob_sha}; no branch or commit created.")
