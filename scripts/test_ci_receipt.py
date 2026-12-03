"""Independently bind native CI metadata and the controller's single receipt."""
from __future__ import annotations

import json
import re
from typing import Any

SOURCE_REPO = "alex-mextner/3d-cli"
WORKFLOW_ID = "3d-snapshot.yml"
JOB_NAME = "3d full gate"
STATUSES = {"success", "running", "waiting", "failure", "cancelled", "skipped", "blocked"}
ACTIVE = {"running", "waiting", "blocked"}
GATE_ARGV = [
    "uv", "run", "--extra", "dev", "--with", "ruff", "--with", "pytest",
    "--with", "pytest-cov", "--with", "pytest-timeout", "--with", "mypy",
    "--with", "fastapi", "--with", "uvicorn", "--with", "markdown", "--with",
    "pyyaml", "--with", "httpx", "--with", "shapely", "--with", "yamllint",
    "python", "tests/run_gate.py",
]
_RECEIPT_LINE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z )?"
    r"3D-SNAPSHOT-RESULT (.+)$"
)


class EvidenceError(RuntimeError):
    """The available evidence cannot establish the requested CI result."""


def positive(value: Any, label: str) -> int:
    if type(value) is not int or value < 1:
        raise EvidenceError(f"{label} must be a positive integer.")
    return value


def object_value(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise EvidenceError(f"{label} must be an object.")
    return value


def verify_run(value: Any, inputs: dict[str, str], workflow_sha: str,
               run_id: int | None = None) -> dict[str, Any]:
    run = object_value(value, "CI run")
    rid = positive(run.get("id"), "CI run ID")
    positive(run.get("run_number"), "CI run number")
    expected = {
        "workflow_id": WORKFLOW_ID, "workflow_sha": workflow_sha,
        "inputs": inputs, "trigger_event": "workflow_dispatch",
    }
    if (run_id is not None and rid != run_id) or any(run.get(key) != item for key, item in expected.items()):
        raise EvidenceError("CI run does not match this exact workflow and snapshot request.")
    if run.get("status") not in STATUSES:
        raise EvidenceError("CI run has an unsupported native status.")
    return run


def select_job(value: Any, run_id: int) -> dict[str, Any]:
    if not isinstance(value, list):
        raise EvidenceError("Native jobs must be an explicit array.")
    jobs = []
    for item in value:
        job = object_value(item, "CI job")
        if job.get("run_id") != run_id:
            raise EvidenceError("CI job belongs to another run.")
        if job.get("name") == JOB_NAME:
            positive(job.get("id"), "CI job ID")
            positive(job.get("attempt"), "CI job attempt")
            if job.get("status") not in STATUSES:
                raise EvidenceError("CI job has an unsupported native status.")
            jobs.append(job)
    if not jobs:
        raise EvidenceError("The full-gate job is missing.")
    latest = max(job["attempt"] for job in jobs)
    selected = [job for job in jobs if job["attempt"] == latest]
    if len(selected) != 1:
        raise EvidenceError("The latest full-gate job attempt is ambiguous.")
    return selected[0]


def _receipts(text: str) -> list[dict[str, Any]]:
    found = []
    for line in text.split("\n"):
        match = _RECEIPT_LINE.fullmatch(line)
        if match:
            try:
                found.append(object_value(json.loads(match.group(1)), "Controller receipt"))
            except ValueError as exc:
                raise EvidenceError("Controller receipt is not valid JSON.") from exc
    return found


def verify_receipt(text: str, inputs: dict[str, str], workflow_sha: str, run_id: int) -> int:
    receipts = _receipts(text)
    if len(receipts) != 1:
        raise EvidenceError("Exactly one controller receipt is required from this native job attempt.")
    receipt = receipts[0]
    expected = {
        "protocol": "3d-snapshot-v1", "inputs": inputs, "pytest_args": [],
        "workflow_sha": workflow_sha, "run_id": run_id, "actual_tree": inputs["expected_tree"],
        "gate_id": "3d-full-v1", "gate_argv": GATE_ARGV, "python_version": "3.11",
    }
    if any(receipt.get(key) != item for key, item in expected.items()):
        raise EvidenceError("Controller receipt does not match this snapshot and fixed full gate.")
    code = receipt.get("exit_code")
    if type(code) is not int or not 0 <= code <= 255:
        raise EvidenceError("Controller receipt has an invalid exit code.")
    if receipt.get("status") != ("success" if code == 0 else "failure"):
        raise EvidenceError("Controller status contradicts its exit code.")
    return code
