"""A locally asserted PASS or framed test output cannot attest a native CI job."""
from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Independent literal from the native 3d-full-v1 controller contract.
EXPECTED_GATE_ARGV = [
    "uv", "run", "--extra", "dev", "--with", "ruff", "--with", "pytest",
    "--with", "pytest-cov", "--with", "pytest-timeout", "--with", "mypy",
    "--with", "fastapi", "--with", "uvicorn", "--with", "markdown",
    "--with", "pyyaml", "--with", "httpx", "--with", "shapely",
    "--with", "yamllint", "python", "tests/run_gate.py",
]


@pytest.fixture
def contract(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("test_ci_receipt")


@pytest.fixture
def inputs() -> dict[str, str]:
    return {"source_repo": "alex-mextner/3d-cli", "base_sha": "a" * 40,
            "patch_blob_sha": "b" * 40, "patch_sha256": "c" * 64,
            "expected_tree": "d" * 40, "request_id": "e" * 32, "pytest_args_json": "[]"}


def receipt(contract: Any, inputs: dict[str, str], **changes: Any) -> dict[str, Any]:
    return {"protocol": "3d-snapshot-v1", "inputs": inputs, "pytest_args": [],
            "workflow_sha": "f" * 40, "run_id": 12, "actual_tree": "d" * 40,
            "gate_id": "3d-full-v1", "gate_argv": EXPECTED_GATE_ARGV, "exit_code": 0,
            "status": "success", "python_version": "3.11", **changes}


def line(value: dict[str, Any]) -> str:
    return "2026-11-18T02:00:00.1234567Z 3D-SNAPSHOT-RESULT " + json.dumps(value) + "\n"


def test_exact_receipt_accepts_only_current_attempt_log_evidence(contract: Any, inputs: dict[str, str]) -> None:
    assert contract.verify_receipt(line(receipt(contract, inputs)), inputs, "f" * 40, 12) == 0


@pytest.mark.parametrize("changes", [
    {"run_id": 13}, {"workflow_sha": "a" * 40}, {"actual_tree": "a" * 40},
    {"gate_argv": ["echo", "PASS"]}, {"python_version": "3.12"},
    {"pytest_args": ["-k", "smoke"]}, {"exit_code": True}, {"status": "failure"},
])
def test_mismatched_or_weakened_receipt_is_rejected(
    contract: Any, inputs: dict[str, str], changes: dict[str, Any],
) -> None:
    with pytest.raises(contract.EvidenceError):
        contract.verify_receipt(line(receipt(contract, inputs, **changes)), inputs, "f" * 40, 12)


def test_framed_child_receipt_and_duplicate_receipts_cannot_pass(contract: Any, inputs: dict[str, str]) -> None:
    genuine = line(receipt(contract, inputs))
    child = "2026-11-18T02:00:00Z 3D-TEST " + json.dumps(genuine) + "\n"
    for raw in (child, genuine + genuine):
        with pytest.raises(contract.EvidenceError):
            contract.verify_receipt(raw, inputs, "f" * 40, 12)


def test_failure_exit_is_preserved_without_becoming_success(contract: Any, inputs: dict[str, str]) -> None:
    raw = line(receipt(contract, inputs, exit_code=124, status="failure"))
    assert contract.verify_receipt(raw, inputs, "f" * 40, 12) == 124


def test_job_selection_uses_latest_attempt_and_rejects_ambiguity(contract: Any) -> None:
    first = {"id": 10, "run_id": 12, "attempt": 1, "name": "3d full gate", "status": "success"}
    latest = {**first, "id": 11, "attempt": 2, "status": "failure"}
    assert contract.select_job([first, latest], 12) == latest
    with pytest.raises(contract.EvidenceError):
        contract.select_job([latest, {**latest, "id": 13}], 12)


def test_run_requires_exact_provider_workflow_trigger_and_inputs(contract: Any, inputs: dict[str, str]) -> None:
    run = {"id": 12, "run_number": 2, "workflow_id": "3d-snapshot.yml",
           "workflow_sha": "f" * 40, "status": "success", "inputs": inputs,
           "trigger_event": "workflow_dispatch"}
    assert contract.verify_run(run, inputs, "f" * 40, 12) == run
    for changed in ({**run, "trigger_event": ""}, {**run, "id": 13},
                    {**run, "inputs": {**inputs, "request_id": "a" * 32}}):
        with pytest.raises(contract.EvidenceError):
            contract.verify_run(changed, inputs, "f" * 40, 12)
