"""contract.py — the functional mates contract (`3d.functional/1`): what a part must hold, against what, under which loads.

WHAT: one YAML (`functional.yaml`, referenced from `3d.yaml` as `functional: FILE` or found next to it):

    schema: 3d.functional/1
    name: tube-clip
    material: PLA                      # a name of `3d materials list`
    print: {axis: Z}                   # the layer stacking axis of the printed part (a signed axis or a vector)
    assumptions: ["5 N total outward load (SPEC.md)"]
    parts:
      clip: {kind: clip, mesh: print/clip.stl, mates: [large_tube]}      # `mates` = the REQUIRED mates
    counterparts:                      # the real thing the part mates with: a mesh, or a measured primitive
      tube_large:
        primitive: {shape: cylinder, diameter_mm: 9, axis: [0, 0, 1], centre_mm: [7.65, 12.65, 5],
                    source: "caliper, 3 points, 2026-11-30"}
        tolerance_mm: 0.1              # +- on the diameter: retention uses the smallest, insertion the largest
    mates:
      - name: large_tube
        part: clip
        counterpart: tube_large
        mount: c_clip                  # c_clip | snap_hook are computed; any other mount is UNVERIFIED
        insertion: {direction: [-1, 0, 0]}          # the way the counterpart moves to ASSEMBLE
        fixed: {side: [-1, 0, 0], depth_mm: 2.4}    # where the part is screwed down (clamped in the model)
        loads: [{name: outward, kind: extraction, direction: [1, 0, 0], force_n: 5}]
        limits: {safety_factor: 2, max_insertion_force_n: 60}
        friction: {retention: 0.15, insertion: 0.5}  # conservative low / high Coulomb values
        expected_opening_mm: 8.75      # OPTIONAL cross-check only: the mesh decides, a mismatch FAILs

INVARIANTS:
  - Validation happens here, before any geometry is loaded: every error names its YAML path
    (`mates[1].loads[0].force_n`) and the accepted values (`errors.InvalidArgument`, exit 2). A missing file is
    `errors.InputNotFound` naming the YAML path that referenced it.
  - A part kind that needs an attachment (`ATTACHMENT_KINDS`) with no mates PARSES: the verdict is MISSING_CONTRACT
    (a FAIL), never a PASS, and never silently skipped.
  - A scalar like `expected_opening_mm` is never an input of the physics; it is only compared with the mesh.
  - Stdlib only (YAML is imported lazily): reachable from the command modules.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from assembly.vec import Vec3, parse_direction, parse_point
from errors import InputNotFound
from functional import fields as f

SCHEMA = "3d.functional/1"

#: part kinds that cannot do their job unaligned and unattached: they MUST carry a contract with mates
ATTACHMENT_KINDS = (
    "clip",
    "cover",
    "lid",
    "bracket",
    "hook",
    "holder",
    "mount",
    "clamp",
    "latch",
    "hanger",
)
#: part kinds that stand on their own
FREESTANDING_KINDS = ("body", "enclosure", "plate", "spacer", "decor", "coupon")
PART_KINDS = ATTACHMENT_KINDS + FREESTANDING_KINDS
#: mounts that have a physics backend; every other mount string parses and is reported UNVERIFIED
SUPPORTED_MOUNTS = ("c_clip", "snap_hook")
#: mounts named in the docs that have no backend yet (informational; any identifier-like mount parses)
DECLARED_MOUNTS = (
    "screw_boss",
    "cover_clamp",
    "press_fit",
    "friction_fit",
    "adhesive",
    "magnet",
    "hinge",
)
LOAD_KINDS = ("extraction",)
PRIMITIVE_SHAPES = ("cylinder",)
DEFAULT_FRICTION = (
    0.15,
    0.5,
)  # retention (low = conservative), insertion (high = conservative)

TOP_KEYS = (
    "schema",
    "name",
    "material",
    "print",
    "assumptions",
    "parts",
    "counterparts",
    "mates",
)
PART_KEYS = ("kind", "mesh", "mates", "tolerance_mm")
COUNTERPART_KEYS = ("mesh", "primitive", "axis", "tolerance_mm")
PRIMITIVE_KEYS = ("shape", "diameter_mm", "axis", "centre_mm", "source")
MATE_KEYS = (
    "name", "part", "counterpart", "mount", "insertion", "fixed", "loads", "limits", "friction",
    "expected_opening_mm", "hook",
)  # fmt: skip
HOOK_KEYS = ("arm", "lead_angle_deg", "retention_angle_deg", "tip_ratio")
ARM_KEYS = ("thickness_mm", "length_mm", "width_mm")


@dataclass(frozen=True)
class Primitive:
    """A sourced and measured cylinder standing in for a counterpart (tube, rod, pin)."""

    shape: str
    diameter_mm: float
    axis: Vec3
    centre_mm: Vec3
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "shape": self.shape, "diameter_mm": self.diameter_mm, "axis": list(self.axis),
            "centre_mm": list(self.centre_mm), "source": self.source,
        }  # fmt: skip


@dataclass(frozen=True)
class Counterpart:
    """What a part mates with: a mesh (then `axis` is its extrusion axis) or a measured primitive."""

    name: str
    mesh: str | None
    primitive: Primitive | None
    tolerance_mm: float
    axis: Vec3 | None = (
        None  # mesh counterparts only: the primitive carries its own axis
    )

    @property
    def axis_vector(self) -> Vec3:
        if self.primitive is not None:
            return self.primitive.axis
        assert self.axis is not None  # parse guarantees `axis` for a mesh counterpart
        return self.axis

    def to_dict(self) -> dict[str, Any]:
        return {
            "mesh": self.mesh,
            "primitive": self.primitive.to_dict() if self.primitive else None,
            "axis": list(self.axis) if self.axis else None,
            "tolerance_mm": self.tolerance_mm,
        }


@dataclass(frozen=True)
class LoadCase:
    name: str
    kind: str
    direction: Vec3
    force_n: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "direction": list(self.direction),
            "force_n": self.force_n,
        }


@dataclass(frozen=True)
class Limits:
    safety_factor: float
    max_insertion_force_n: float | None
    strain_fraction: float = 1.0
    repeated_use: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "safety_factor": self.safety_factor, "max_insertion_force_n": self.max_insertion_force_n,
            "strain_fraction": self.strain_fraction, "repeated_use": self.repeated_use,
        }  # fmt: skip


@dataclass(frozen=True)
class Friction:
    retention: float
    insertion: float
    declared: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"retention": self.retention, "insertion": self.insertion}


@dataclass(frozen=True)
class Fixed:
    """The side of the part that is screwed down: nodes within `depth_mm` of that side are clamped."""

    side: Vec3
    depth_mm: float

    def to_dict(self) -> dict[str, Any]:
        return {"side": list(self.side), "depth_mm": self.depth_mm}


@dataclass(frozen=True)
class HookSpec:
    """Cantilever arm of a `snap_hook` mate (the closed-form screen of `structural.hooks`)."""

    thickness_mm: float
    length_mm: float
    width_mm: float
    lead_angle_deg: float
    retention_angle_deg: float
    tip_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm": {"thickness_mm": self.thickness_mm, "length_mm": self.length_mm, "width_mm": self.width_mm},
            "lead_angle_deg": self.lead_angle_deg, "retention_angle_deg": self.retention_angle_deg,
            "tip_ratio": self.tip_ratio,
        }  # fmt: skip


@dataclass(frozen=True)
class MateContract:
    name: str
    part: str
    counterpart: str
    mount: str
    loads: tuple[LoadCase, ...]
    limits: Limits
    friction: Friction
    insertion_direction: Vec3 | None = None
    fixed: Fixed | None = None
    hook: HookSpec | None = None
    expected_opening_mm: float | None = None

    @property
    def supported(self) -> bool:
        return self.mount in SUPPORTED_MOUNTS

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "part": self.part, "counterpart": self.counterpart, "mount": self.mount,
            "loads": [load.to_dict() for load in self.loads], "limits": self.limits.to_dict(),
            "friction": self.friction.to_dict(),
            "insertion_direction": list(self.insertion_direction) if self.insertion_direction else None,
            "fixed": self.fixed.to_dict() if self.fixed else None,
            "hook": self.hook.to_dict() if self.hook else None,
            "expected_opening_mm": self.expected_opening_mm,
        }  # fmt: skip


@dataclass(frozen=True)
class PartContract:
    name: str
    kind: str
    mesh: str
    required_mates: tuple[str, ...]
    tolerance_mm: float = 0.0

    @property
    def needs_attachment(self) -> bool:
        return self.kind in ATTACHMENT_KINDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "mesh": self.mesh, "mates": list(self.required_mates),
            "tolerance_mm": self.tolerance_mm,
        }  # fmt: skip


@dataclass(frozen=True)
class FunctionalContract:
    name: str
    path: Path | None
    base_dir: Path
    material: str
    print_axis: Vec3
    assumptions: tuple[str, ...]
    parts: Mapping[str, PartContract]
    counterparts: Mapping[str, Counterpart]
    mates: tuple[MateContract, ...]
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def mate(self, name: str) -> MateContract:
        for mate in self.mates:
            if mate.name == name:
                return mate
        raise f.bad(
            "--mate", name, [m.name for m in self.mates] or ["(no mates declared)"]
        )

    def mates_of(self, part: str) -> list[MateContract]:
        return [m for m in self.mates if m.part == part]

    def part_mesh(self, part: str) -> Path:
        return self.resolve(self.parts[part].mesh)

    def counterpart_mesh(self, counterpart: str) -> Path | None:
        mesh = self.counterparts[counterpart].mesh
        return None if mesh is None else self.resolve(mesh)

    def resolve(self, text: str) -> Path:
        path = Path(os.path.expanduser(text))
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    def to_dict(self) -> dict[str, Any]:
        """The canonical form: parsed values only (a direction `+X` and `[1, 0, 0]` are the same contract)."""
        return {
            "schema": SCHEMA,
            "name": self.name,
            "material": self.material,
            "print_axis": list(self.print_axis),
            "assumptions": list(self.assumptions),
            "parts": {n: p.to_dict() for n, p in sorted(self.parts.items())},
            "counterparts": {
                n: c.to_dict() for n, c in sorted(self.counterparts.items())
            },
            "mates": [m.to_dict() for m in sorted(self.mates, key=lambda m: m.name)],
        }


def canonical_json(contract: FunctionalContract) -> str:
    return json.dumps(
        contract.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def contract_sha256(contract: FunctionalContract) -> str:
    return hashlib.sha256(canonical_json(contract).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- parsing
def _parse_primitive(value: Any, where: str) -> Primitive:
    block = f.mapping(value, where, PRIMITIVE_KEYS)
    shape = str(block.get("shape", "cylinder"))
    if shape not in PRIMITIVE_SHAPES:
        raise f.bad(f"{where}.shape", shape, list(PRIMITIVE_SHAPES))
    return Primitive(
        shape,
        f.number(block.get("diameter_mm"), f"{where}.diameter_mm", positive=True),
        parse_direction(block.get("axis"), f"{where}.axis", command=f.CMD),
        parse_point(block.get("centre_mm"), f"{where}.centre_mm", command=f.CMD),
        f.text(
            block.get("source"),
            f"{where}.source",
            "a measurement note or URL (how this diameter and position were obtained)",
        ),
    )


def _parse_counterpart(name: str, value: Any) -> Counterpart:
    where = f"counterparts.{name}"
    block = f.mapping(value, where, COUNTERPART_KEYS)
    has_mesh, has_primitive = (
        block.get("mesh") is not None,
        block.get("primitive") is not None,
    )
    if has_mesh == has_primitive:
        raise f.bad(where, "mesh and primitive" if has_mesh else "neither", ["mesh: PATH", "primitive: {...}"],
                    "A counterpart is the real geometry: exactly one of `mesh` or `primitive`.")  # fmt: skip
    mesh = (
        f.text(block["mesh"], f"{where}.mesh", "a mesh path (.stl/.3mf/.obj/.ply)")
        if has_mesh
        else None
    )
    primitive = (
        _parse_primitive(block["primitive"], f"{where}.primitive")
        if has_primitive
        else None
    )
    tolerance = f.opt_number(block, "tolerance_mm", where, minimum=0.0)
    axis: Vec3 | None = None
    if has_mesh:
        axis = parse_direction(block.get("axis"), f"{where}.axis", command=f.CMD)
    elif block.get("axis") is not None:
        raise f.bad(
            f"{where}.axis",
            "given next to a primitive",
            ["the primitive carries its own `axis`"],
        )
    return Counterpart(
        name, mesh, primitive, 0.0 if tolerance is None else tolerance, axis
    )


def _parse_loads(value: Any, where: str) -> tuple[LoadCase, ...]:
    if not isinstance(value, list) or not value:
        raise f.bad(where, value, ["a non-empty list of load cases"])
    out: list[LoadCase] = []
    seen: set[str] = set()
    for i, item in enumerate(value):
        w = f"{where}[{i}]"
        block = f.mapping(item, w, ("name", "kind", "direction", "force_n"))
        kind = str(block.get("kind", "extraction"))
        if kind not in LOAD_KINDS:
            raise f.bad(f"{w}.kind", kind, list(LOAD_KINDS))
        name = f.name(block.get("name", f"load{i + 1}"), f"{w}.name")
        if name in seen:
            raise f.bad(f"{w}.name", name, ["a unique load name"])
        seen.add(name)
        out.append(
            LoadCase(
                name,
                kind,
                parse_direction(
                    block.get("direction"), f"{w}.direction", command=f.CMD
                ),
                f.number(block.get("force_n"), f"{w}.force_n", positive=True),
            )
        )
    return tuple(out)


def _parse_limits(value: Any, where: str, *, needs_insertion_cap: bool) -> Limits:
    block = f.mapping(
        value,
        where,
        ("safety_factor", "max_insertion_force_n", "strain_fraction", "repeated_use"),
    )
    cap = f.opt_number(block, "max_insertion_force_n", where, positive=True)
    if cap is None and needs_insertion_cap:
        raise f.bad(
            f"{where}.max_insertion_force_n",
            None,
            ["a force in N > 0 (the hand-assembly budget)"],
        )
    fraction = f.opt_number(block, "strain_fraction", where, positive=True, maximum=1.0)
    repeated = block.get("repeated_use")
    return Limits(
        f.number(block.get("safety_factor"), f"{where}.safety_factor", minimum=1.0),
        cap,
        1.0 if fraction is None else fraction,
        False if repeated is None else f.flag(repeated, f"{where}.repeated_use"),
    )


def _parse_friction(value: Any, where: str) -> Friction:
    if value is None:
        return Friction(DEFAULT_FRICTION[0], DEFAULT_FRICTION[1], declared=False)
    block = f.mapping(value, where, ("retention", "insertion"))
    values: list[float] = []
    for key, default in zip(("retention", "insertion"), DEFAULT_FRICTION, strict=True):
        raw = block.get(key)
        mu = default if raw is None else f.number(raw, f"{where}.{key}", minimum=0.0)
        if mu >= 1.0:
            raise f.bad(f"{where}.{key}", raw, ["a Coulomb coefficient in [0, 1)"])
        values.append(mu)
    return Friction(values[0], values[1])


def _parse_fixed(value: Any, where: str) -> Fixed:
    block = f.mapping(value, where, ("side", "depth_mm"))
    return Fixed(
        parse_direction(block.get("side"), f"{where}.side", command=f.CMD),
        f.number(block.get("depth_mm"), f"{where}.depth_mm", positive=True),
    )


def _parse_hook(value: Any, where: str) -> HookSpec:
    block = f.mapping(value, where, HOOK_KEYS)
    arm = f.mapping(block.get("arm"), f"{where}.arm", ARM_KEYS)
    lead = f.opt_number(block, "lead_angle_deg", where, minimum=0.0)
    hold = f.opt_number(block, "retention_angle_deg", where, minimum=0.0)
    tip = f.opt_number(block, "tip_ratio", where, positive=True, maximum=1.0)
    for key, angle in (("lead_angle_deg", lead), ("retention_angle_deg", hold)):
        if angle is not None and angle >= 90.0:
            raise f.bad(f"{where}.{key}", angle, ["an angle in [0, 90) degrees"])
    return HookSpec(
        f.number(arm.get("thickness_mm"), f"{where}.arm.thickness_mm", positive=True),
        f.number(arm.get("length_mm"), f"{where}.arm.length_mm", positive=True),
        f.number(arm.get("width_mm"), f"{where}.arm.width_mm", positive=True),
        30.0 if lead is None else lead,
        45.0 if hold is None else hold,
        1.0 if tip is None else tip,
    )


def _parse_mate(index: int, value: Any) -> MateContract:
    where = f"mates[{index}]"
    block = f.mapping(value, where, MATE_KEYS)
    mount = block.get("mount")
    if not isinstance(mount, str) or not mount.strip():
        raise f.bad(
            f"{where}.mount",
            mount,
            [*SUPPORTED_MOUNTS, "any other mount is accepted and reported UNVERIFIED"],
        )
    mount = mount.strip()
    direction: Vec3 | None = None
    if block.get("insertion") is not None:
        direction = parse_direction(
            f.mapping(block["insertion"], f"{where}.insertion", ("direction",)).get(
                "direction"
            ),
            f"{where}.insertion.direction",
            command=f.CMD,
        )
    clip = mount == "c_clip"
    if clip and direction is None:
        raise f.bad(
            f"{where}.insertion.direction",
            None,
            ["a direction the counterpart moves to assemble"],
        )
    fixed = (
        _parse_fixed(block["fixed"], f"{where}.fixed")
        if block.get("fixed") is not None
        else None
    )
    if clip and fixed is None:
        raise f.bad(
            f"{where}.fixed",
            None,
            ["{side: DIRECTION, depth_mm: N} (where the part is screwed down)"],
        )
    hook = (
        _parse_hook(block["hook"], f"{where}.hook")
        if block.get("hook") is not None
        else None
    )
    if mount == "snap_hook" and hook is None:
        raise f.bad(
            f"{where}.hook",
            None,
            ["{arm: {thickness_mm, length_mm, width_mm}, lead_angle_deg, ...}"],
        )
    return MateContract(
        name=f.name(block.get("name", f"mate{index + 1}"), f"{where}.name"),
        part=f.name(block.get("part"), f"{where}.part"),
        counterpart=f.name(block.get("counterpart"), f"{where}.counterpart"),
        mount=mount,
        loads=_parse_loads(block.get("loads"), f"{where}.loads"),
        limits=_parse_limits(
            block.get("limits"), f"{where}.limits", needs_insertion_cap=clip
        ),
        friction=_parse_friction(block.get("friction"), f"{where}.friction"),
        insertion_direction=direction,
        fixed=fixed,
        hook=hook,
        expected_opening_mm=f.opt_number(
            block, "expected_opening_mm", where, positive=True
        ),
    )


def _parse_part(name: str, value: Any) -> PartContract:
    where = f"parts.{name}"
    block = f.mapping(value, where, PART_KEYS)
    kind = block.get("kind")
    if kind not in PART_KINDS:
        raise f.bad(f"{where}.kind", kind, list(PART_KINDS))
    mates = block.get("mates", [])
    if not isinstance(mates, Sequence) or isinstance(mates, str):
        raise f.bad(f"{where}.mates", mates, ["a list of mate names"])
    tolerance = f.opt_number(block, "tolerance_mm", where, minimum=0.0)
    return PartContract(
        name,
        str(kind),
        f.text(block.get("mesh"), f"{where}.mesh", "a mesh path (.stl/.3mf/.obj/.ply)"),
        tuple(f.name(m, f"{where}.mates[{i}]") for i, m in enumerate(mates)),
        0.0 if tolerance is None else tolerance,
    )


def _check_references(
    parts: Mapping[str, PartContract],
    counterparts: Mapping[str, Counterpart],
    mates: Sequence[MateContract],
) -> None:
    names = [m.name for m in mates]
    for i, mate in enumerate(mates):
        if names.count(mate.name) > 1:
            raise f.bad(f"mates[{i}].name", mate.name, ["unique mate names"])
        if mate.part not in parts:
            raise f.bad(
                f"mates[{i}].part", mate.part, sorted(parts) or ["(no parts declared)"]
            )
        if mate.counterpart not in counterparts:
            raise f.bad(
                f"mates[{i}].counterpart",
                mate.counterpart,
                sorted(counterparts) or ["(no counterparts declared)"],
            )
    for part in parts.values():
        owned = [m.name for m in mates if m.part == part.name]
        for j, required in enumerate(part.required_mates):
            if required not in owned:
                raise f.bad(f"parts.{part.name}.mates[{j}]", required, owned or ["(no mate names this part)"],
                            "A required mate is defined under `mates:` with `part:` set to this part.")  # fmt: skip


def parse_contract(
    doc: Any, *, base_dir: Path, path: Path | None = None
) -> FunctionalContract:
    """Validate a contract document (already loaded from YAML) and build the typed `FunctionalContract`."""
    top = f.mapping(doc, "functional", TOP_KEYS)
    schema = top.get("schema")
    if schema != SCHEMA:
        raise f.bad("schema", schema, [SCHEMA])
    raw_parts = f.mapping(top.get("parts"), "parts")
    if not raw_parts:
        raise f.bad("parts", "empty", ["at least one part"])
    parts = {
        f.name(n, "parts.<name>"): _parse_part(str(n), v) for n, v in raw_parts.items()
    }
    counterparts = {
        f.name(n, "counterparts.<name>"): _parse_counterpart(str(n), v)
        for n, v in f.mapping(top.get("counterparts", {}), "counterparts").items()
    }
    raw_mates = top.get("mates", [])
    if not isinstance(raw_mates, list):
        raise f.bad("mates", raw_mates, ["a list of mates"])
    mates = tuple(_parse_mate(i, m) for i, m in enumerate(raw_mates))
    _check_references(parts, counterparts, mates)
    material = f.text(
        top.get("material"), "material", "a material of `3d materials list` (e.g. PLA)"
    )
    print_block = f.mapping(top.get("print"), "print", ("axis",))
    assumptions = top.get("assumptions", [])
    if not isinstance(assumptions, list):
        raise f.bad("assumptions", assumptions, ["a list of texts"])
    return FunctionalContract(
        name=str(top.get("name") or (path.stem if path else "functional")),
        path=path,
        base_dir=base_dir.resolve(),
        material=material,
        print_axis=parse_direction(
            print_block.get("axis"), "print.axis", command=f.CMD
        ),
        assumptions=tuple(
            f.text(a, f"assumptions[{i}]") for i, a in enumerate(assumptions)
        ),
        parts=parts,
        counterparts=counterparts,
        mates=mates,
        raw=dict(top),
    )


def read_document(path: Path) -> Any:
    """The YAML (or JSON) document of a contract file; a missing file is `InputNotFound`."""
    if not path.is_file():
        raise InputNotFound(str(path), command=f.CMD)
    body = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise f.bad(
                str(path), f"invalid JSON: {exc}", [f"a {SCHEMA} document"]
            ) from exc
    import yaml

    try:
        return yaml.safe_load(body)
    except yaml.YAMLError as exc:
        raise f.bad(
            str(path), f"invalid YAML: {exc}", [f"a {SCHEMA} document"]
        ) from exc


def load_contract(path: Path) -> FunctionalContract:
    """Read, validate and check that every referenced mesh file exists (naming the YAML path that referenced it)."""
    contract = parse_contract(
        read_document(path), base_dir=path.parent, path=path.resolve()
    )
    for name, part in contract.parts.items():
        _require_file(contract.resolve(part.mesh), f"parts.{name}.mesh")
    for name, counterpart in contract.counterparts.items():
        if counterpart.mesh is not None:
            _require_file(
                contract.resolve(counterpart.mesh), f"counterparts.{name}.mesh"
            )
    return contract


def _require_file(path: Path, where: str) -> None:
    if not path.is_file():
        raise InputNotFound(f"{path} (referenced by {where})", command=f.CMD)
