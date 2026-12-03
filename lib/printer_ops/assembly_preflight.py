"""Recheck embedded functional covers on the actual source 3MF before printing.

Stdlib only. The normal assembly worker supplies all geometric evidence; embedded
specs and old PASS strings cannot waive a new measurement. No printer access.
"""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

from printer_ops.preflight import FAIL, PASS, SKIP, UNVERIFIED, Check

ENTRY = "Metadata/3d_assembly.json"
BIN_3D = Path(__file__).resolve().parents[2] / "bin" / "3d"


def _declared_covers(project: Path) -> list[str]:
    with zipfile.ZipFile(project) as archive:
        if ENTRY not in archive.namelist():
            return []
        doc = json.loads(archive.read(ENTRY))
    if not isinstance(doc, dict) or not isinstance(doc.get("spec"), dict):
        raise ValueError("invalid embedded assembly specification")
    covers = doc["spec"].get("covers", [])
    if not isinstance(covers, list):
        raise ValueError("embedded covers must be a list")
    names = []
    for cover in covers:
        if not isinstance(cover, dict) or not isinstance(cover.get("name"), str):
            raise ValueError("each embedded cover needs a name")
        names.append(cover["name"])
    return names


def _run(project: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BIN_3D), "assembly", "check", str(project), "--json"],
        capture_output=True,
        text=True,
        timeout=900,
    )


def _measured(
    result: subprocess.CompletedProcess[str], names: list[str], project: Path
) -> list[Check]:
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return [
            Check(
                "assembly",
                FAIL,
                "assembly worker returned no valid evidence",
                [result.stderr[-1000:]],
            )
        ]
    covers = payload.get("covers", []) if isinstance(payload, dict) else []
    observed = (
        [
            str(c["name"])
            for c in covers
            if isinstance(c, dict) and isinstance(c.get("name"), str)
        ]
        if isinstance(covers, list)
        else []
    )
    if sorted(observed) != sorted(names):
        return [
            Check(
                "assembly", FAIL, "cover evidence does not match the embedded contracts"
            )
        ]
    good = result.returncode == 0 and payload.get("ok") is True
    lines = [
        f"{c['name']}: geometry {str(c.get('status')).upper()}, "
        f"physical fit / retention UNVERIFIED"
        for c in covers
    ]
    return [
        Check(
            "assembly",
            PASS if good else FAIL,
            f"rechecked {len(names)} cover contract(s) on {project.name}",
            lines,
        ),
        Check(
            "cover fit",
            UNVERIFIED,
            "CAD does not establish printed insertion or pull-off force",
        ),
    ]


def check_assembly_covers(project: Path | None) -> list[Check]:
    if project is None:
        return [
            Check(
                "assembly", SKIP, "no source 3MF; functional cover geometry not checked"
            )
        ]
    try:
        names = _declared_covers(project)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        return [Check("assembly", FAIL, f"cannot read embedded cover contracts: {exc}")]
    if not names:
        return [Check("assembly", SKIP, "source 3MF has no embedded cover contracts")]
    try:
        result = _run(project)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [Check("assembly", FAIL, f"cover geometry was not checked: {exc}")]
    return _measured(result, names, project)
