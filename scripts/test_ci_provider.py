"""Structured access to the installed, host-bound native CI snapshot adapter."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from test_ci_log import RunLog

CAPABILITIES = {
    "protocol": "3d-snapshot-v1", "ci_host": "git.hyperide.ai",
    "ci_repo": "ultrabricks/agent-tools", "workflow_id": "3d-snapshot.yml",
    "source_repo": "alex-mextner/3d-cli", "max_patch_bytes": 8388608,
    "timeout_seconds": 5400, "receipt_prefix": "3D-SNAPSHOT-RESULT ",
}
_OPERATIONS = {"capabilities", "main", "dispatch", "reconcile", "run", "jobs", "logs", "cancel"}
_LOG_PATH = re.compile(r"\blog=(/tmp/forgejo-[^\s]+\.log)")


class ProviderError(RuntimeError):
    """The provider result is unavailable; dispatch must not be retried blindly."""


def execute(command: list[str], payload: dict[str, Any] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command, input=None if payload is None else json.dumps(payload, ensure_ascii=False),
            capture_output=True, encoding="utf-8", errors="replace", timeout=90,
            start_new_session=True, check=False,
            env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProviderError(f"Native command unavailable: {type(exc).__name__}") from exc


def decode(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ProviderError("Native CI adapter returned invalid JSON.") from exc


class Provider:
    def __init__(self, adapter: Path, log: RunLog) -> None:
        self.adapter = adapter
        self.log = log
        self.owned_logs: set[Path] = set()

    @classmethod
    def discover(cls, log: RunLog) -> Provider:
        result = execute(["rig", "config", "get", "agent_tools_source", "--global", "--json"])
        if result.returncode:
            raise ProviderError(f"Cannot resolve the native catalog (exit {result.returncode}).")
        root = decode(result.stdout)
        if not isinstance(root, str):
            raise ProviderError("Rig must identify an absolute native catalog path.")
        try:
            catalog = Path(root).expanduser()
        except RuntimeError as exc:
            raise ProviderError("Rig catalog home directory cannot be resolved.") from exc
        if not catalog.is_absolute():
            raise ProviderError("Rig must identify an absolute native catalog path.")
        adapter = catalog / "ci" / "snapshot-tests" / "forgejo.py"
        if not adapter.is_file():
            raise ProviderError("The configured catalog has no released CI snapshot adapter.")
        provider = cls(adapter.resolve(), log)
        if provider.request("capabilities") != CAPABILITIES:
            raise ProviderError("The native CI adapter does not match the fixed full-gate protocol.")
        return provider

    def _text(self, operation: str, args: tuple[str, ...], payload: dict[str, Any] | None) -> str:
        if operation not in _OPERATIONS:
            raise ProviderError(f"Unsupported CI operation: {operation}")
        result = execute(["python3", str(self.adapter), operation, *args], payload)
        for raw_path in _LOG_PATH.findall(result.stderr):
            self.owned_logs.add(Path(raw_path))
            self.log.record("adapter-log", raw_path)
        if result.stderr.strip():
            self.log.record("adapter", result.stderr.strip())
        if result.returncode:
            raise ProviderError(f"Native CI {operation} failed (exit {result.returncode}).")
        return result.stdout

    def request(self, operation: str, *args: str, payload: dict[str, Any] | None = None) -> Any:
        return decode(self._text(operation, args, payload))

    def logs(self, run_id: int, job_id: int, attempt: int, request_id: str) -> str:
        return self._text(
            "logs", (str(run_id), str(job_id), "--attempt", str(attempt), "--request-id", request_id), None,
        )
