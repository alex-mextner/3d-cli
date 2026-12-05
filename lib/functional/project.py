"""project.py — find the contract of a project and the parts of `3d.yaml` that need one (stdlib only).

WHAT: `locate(target)` takes a project directory, a `3d.yaml`, or a contract file and returns where the contract is
  (`functional: FILE` in `3d.yaml`, else `functional.yaml` next to it) and which `3d.yaml` parts declare a kind that
  needs an attachment (`kind: clip|cover|bracket|...`, a new optional key that `lib/project.py` keeps in `Part.raw`).
  `cross_check` ties a loaded contract to the project's parts.
WHY: a part that needs an attachment but has no contract or no mate must not be able to PASS: the verifier needs the
  list of such parts independently of whatever the contract says.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from errors import InputNotFound
from functional import fields as f
from functional.contract import ATTACHMENT_KINDS, PART_KINDS, FunctionalContract
from project import PROJECT_FILE, Project, load_project

if TYPE_CHECKING:
    from collections.abc import Mapping

CONTRACT_NAMES = ("functional.yaml", "functional.yml", "functional.json")


@dataclass(frozen=True)
class Located:
    root: Path  # the project directory (or the directory of a bare contract)
    project: Project | None
    contract_path: Path | None
    attachment_parts: Mapping[str, str] = field(
        default_factory=dict
    )  # 3d.yaml part -> its attachment kind


def locate(target: Path) -> Located:
    """Resolve a project directory / `3d.yaml` / contract file into a `Located`."""
    if target.is_dir():
        if (target / PROJECT_FILE).is_file():
            return _from_project(target / PROJECT_FILE)
        found = _default_contract(target)
        if found is None:
            raise InputNotFound(str(target / PROJECT_FILE), command=f.CMD)
        return Located(target.resolve(), None, found.resolve())
    if not target.is_file():
        raise InputNotFound(str(target), command=f.CMD)
    if target.name == PROJECT_FILE:
        return _from_project(target)
    return Located(target.resolve().parent, None, target.resolve())


def _default_contract(root: Path) -> Path | None:
    for name in CONTRACT_NAMES:
        if (root / name).is_file():
            return root / name
    return None


def _from_project(path: Path) -> Located:
    project = load_project(path, command=f.CMD, check_files=False)
    contract = _contract_of(project)
    return Located(project.root, project, contract, _attachment_parts(project))


def _contract_of(project: Project) -> Path | None:
    declared = project.raw.get("functional")
    if declared is None:
        default = _default_contract(project.root)
        return None if default is None else default.resolve()
    if not isinstance(declared, str) or not declared.strip():
        raise f.bad(
            "functional", declared, ["a path to a functional.yaml, relative to 3d.yaml"]
        )
    path = (project.root / declared).resolve()
    if not path.is_file():
        raise InputNotFound(
            f"{path} (referenced by `functional:` in {PROJECT_FILE})", command=f.CMD
        )
    return path


def _attachment_parts(project: Project) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, part in project.parts.items():
        kind = part.raw.get("kind")
        if kind is None:
            continue
        if kind not in PART_KINDS:
            raise f.bad(f"parts.{name}.kind", kind, list(PART_KINDS))
        if kind in ATTACHMENT_KINDS:
            out[name] = str(kind)
    return out


def cross_check(located: Located, contract: FunctionalContract) -> None:
    """Every contract part is a part of `3d.yaml`, with the same kind when `3d.yaml` states one."""
    project = located.project
    if project is None:
        return
    for name, part in contract.parts.items():
        if name not in project.parts:
            raise f.bad(
                f"parts.{name}",
                "not a part of 3d.yaml",
                sorted(project.parts) or ["(no parts)"],
            )
        declared = project.parts[name].raw.get("kind")
        if declared is not None and declared != part.kind:
            raise f.bad(
                f"parts.{name}.kind",
                f"{part.kind} (3d.yaml says {declared})",
                [str(declared)],
                "The contract and 3d.yaml describe the same part: write the same kind in both.",
            )
