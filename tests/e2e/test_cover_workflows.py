"""Real CLI workflows for cover gates, including the project that preflight checks."""

from __future__ import annotations

import json
import hashlib
from pathlib import Path

from assembly_fixtures import write_spec
from cover_fixtures import cover_fixture
from printer_ops.assembly_preflight import check_assembly_covers

from .workflow_helper import run_cli


def test_lint_routes_to_actual_assembly_geometry_and_names_physical_limits(
    tmp_path: Path,
) -> None:
    path = write_spec(tmp_path, cover_fixture(tmp_path))
    result = run_cli(tmp_path, "lint", "--assembly", str(path), "--json", timeout=300)
    assert result.returncode == 0, result.stderr + result.stdout
    payload = json.loads(result.stdout)
    assert payload["covers"][0]["physical_retention"] == "UNVERIFIED"
    broken = write_spec(tmp_path, cover_fixture(tmp_path, "roof-window"))
    result = run_cli(tmp_path, "lint", "--assembly", str(broken), timeout=300)
    assert result.returncode == 1, result.stderr + result.stdout
    assert "COVER shroud: geometry FAIL" in result.stdout
    assert "UNVERIFIED" in result.stdout


def test_embedded_cover_is_rechecked_by_preflight_without_optional_flags(
    tmp_path: Path,
) -> None:
    path = write_spec(tmp_path, cover_fixture(tmp_path, "missing-side"))
    out = tmp_path / "print.3mf"
    result = run_cli(
        tmp_path,
        "assembly",
        "position",
        str(path),
        "--3mf",
        str(out),
        "--yes",
        timeout=300,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    checks = check_assembly_covers(out)
    assert checks[0].status == "FAIL", checks
    assert checks[1].status == "UNVERIFIED"


def test_assembly_lint_help_and_invalid_option_mix(tmp_path: Path) -> None:
    help_result = run_cli(tmp_path, "lint", "--help")
    assert help_result.returncode == 0 and "--assembly SPEC" in help_result.stdout
    result = run_cli(tmp_path, "lint", "--assembly", "a.yaml", "--all")
    assert result.returncode == 2


def test_print_reference_pin_detects_change_and_missing_file(tmp_path: Path) -> None:
    doc = cover_fixture(tmp_path)
    doc["parts"]["body"]["role"] = "stand_in"
    reference = tmp_path / "body.stl"
    original = reference.read_bytes()
    doc["covers"][0]["source_sha256"] = {"body": hashlib.sha256(original).hexdigest()}
    path = write_spec(tmp_path, doc)
    out = tmp_path / "pinned.3mf"
    positioned = run_cli(
        tmp_path,
        "assembly",
        "position",
        str(path),
        "--3mf",
        str(out),
        "--yes",
        timeout=300,
    )
    assert positioned.returncode == 0, positioned.stderr
    assert check_assembly_covers(out)[0].status == "PASS"
    reference.write_bytes(b"changed!" + original[8:])
    assert check_assembly_covers(out)[0].status == "FAIL"
    reference.unlink()
    assert check_assembly_covers(out)[0].status == "FAIL"
