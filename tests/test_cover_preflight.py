"""Preflight discovers cover contracts and remeasures them; it cannot consume a saved PASS."""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest
from printer_ops import assembly_preflight as gate


def project(tmp: Path, covers: Any) -> Path:
    out = tmp / "covers.3mf"
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(
            gate.ENTRY,
            json.dumps({"spec": {"covers": covers}, "previous_result": "PASS"}),
        )
    return out


def test_missing_contract_is_explicit_skip(tmp_path: Path) -> None:
    assert gate.check_assembly_covers(None)[0].status == "SKIP"
    assert gate.check_assembly_covers(project(tmp_path, []))[0].status == "SKIP"


def test_saved_pass_never_replaces_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = project(tmp_path, [{"name": "cap"}])
    called = []

    def failed(path: Path) -> subprocess.CompletedProcess[str]:
        called.append(path)
        return subprocess.CompletedProcess(
            [],
            1,
            json.dumps({"ok": False, "covers": [{"name": "cap", "status": "fail"}]}),
            "",
        )

    monkeypatch.setattr(gate, "_run", failed)
    checks = gate.check_assembly_covers(source)
    assert called == [source]
    assert [check.status for check in checks] == ["FAIL", "UNVERIFIED"]


def test_geometry_pass_is_always_accompanied_by_physical_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = project(tmp_path, [{"name": "cap"}])
    payload = {"ok": True, "covers": [{"name": "cap", "status": "pass"}]}
    monkeypatch.setattr(
        gate,
        "_run",
        lambda path: subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
    )
    assert [check.status for check in gate.check_assembly_covers(source)] == [
        "PASS",
        "UNVERIFIED",
    ]


@pytest.mark.parametrize(
    "payload", [{"ok": True, "covers": []}, "PASS", {"ok": True, "covers": "PASS"}]
)
def test_missing_or_malformed_evidence_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: Any
) -> None:
    source = project(tmp_path, [{"name": "cap"}])
    monkeypatch.setattr(
        gate,
        "_run",
        lambda path: subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
    )
    assert gate.check_assembly_covers(source)[0].status == "FAIL"


def test_corrupt_embedded_contract_is_not_treated_as_absent(tmp_path: Path) -> None:
    assert gate.check_assembly_covers(project(tmp_path, "invalid"))[0].status == "FAIL"
