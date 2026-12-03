"""Private request locators; a local cache never constitutes a test result."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from test_ci_receipt import SOURCE_REPO, EvidenceError, object_value, positive
from test_snapshot import Snapshot

TRUSTED_FILES = {
    ".github/workflows/3d-snapshot.yml",
    "ci/snapshot-tests/snapshot_contract.py",
    "ci/snapshot-tests/snapshot_runtime.py",
    "ci/snapshot-tests/snapshot_log.py",
    "ci/snapshot-tests/snapshot_identity.py",
    "ci/snapshot-tests/run_snapshot.py",
}


class GateError(RuntimeError):
    """An explicit refusal or an interruption, never a local test fallback."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def hexadecimal(value: Any, length: int, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{" + str(length) + "}", value):
        raise EvidenceError(f"{label} must be a {length}-digit lowercase hexadecimal value.")
    return value


def trusted_main(value: Any) -> str:
    result = object_value(value, "Trusted native workflow")
    head = hexadecimal(result.get("head_sha"), 40, "Workflow SHA")
    hexadecimal(result.get("catalog_sha"), 40, "Native catalog SHA")
    files = object_value(result.get("trusted_files"), "Trusted native files")
    if set(files) != TRUSTED_FILES:
        raise EvidenceError("The native catalog has a different trusted controller manifest.")
    for path, digest in files.items():
        hexadecimal(digest, 64, f"Trusted file digest: {path}")
    return head


def inputs_for(snapshot: Snapshot, request_id: str) -> dict[str, str]:
    return {
        "source_repo": SOURCE_REPO, "base_sha": snapshot.base_sha,
        "patch_blob_sha": snapshot.patch_blob_sha, "patch_sha256": snapshot.patch_sha256,
        "expected_tree": snapshot.expected_tree, "request_id": request_id,
        "pytest_args_json": "[]",
    }


class RequestCache:
    """Store only provider identity, with a crash-safe pending record before POST."""

    def __init__(self, directory: Path, snapshot: Snapshot, workflow_sha: str) -> None:
        identity = inputs_for(snapshot, "")
        identity["workflow_sha"] = workflow_sha
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        self.directory = directory
        self.path = directory / f"{digest}.json"
        self.lock_path = directory / f"{digest}.lock"

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as lock:
            os.fchmod(lock.fileno(), 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def load(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            with self.path.open(encoding="utf-8") as source:
                saved = object_value(json.loads(source.read(4097)), "Cached CI locator")
        except (OSError, ValueError) as exc:
            raise GateError("Cannot read the private CI request locator; no request was retried.") from exc
        if set(saved) != {"request_id", "run_id"}:
            raise GateError("The private CI locator contains unsupported fields.")
        hexadecimal(saved["request_id"], 32, "Saved request ID")
        if saved["run_id"] is not None:
            positive(saved["run_id"], "Saved run ID")
        return saved

    def save(self, request_id: str, run_id: int | None) -> None:
        descriptor, name = tempfile.mkstemp(prefix=".pending-", dir=self.directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump({"request_id": request_id, "run_id": run_id}, output, sort_keys=True)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
            directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)
