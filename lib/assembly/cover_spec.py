"""Functional contracts for rectangular shrouds, validated before loading geometry.

The contract states design intent; only cover_check measures evidence from meshes.
Physical retention is deliberately not an input: CAD cannot certify a printed fit.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from errors import InvalidArgument

Bounds = tuple[float, float, float, float, float, float]
FACES = ("-X", "+X", "-Y", "+Y", "-Z", "+Z")


def face_axis(face: str) -> int:
    return "XYZ".index(face[1])


@dataclass(frozen=True)
class Opening:
    face: str
    part: str
    zone: Bounds
    clearance_mm: float
    reason: str


@dataclass(frozen=True)
class Contact:
    name: str
    face: str
    zone: Bounds


@dataclass(frozen=True)
class Retention:
    mechanism: str
    min_interference_mm: float
    max_interference_mm: float
    min_contact_area_mm2: float
    min_backing_mm: float
    max_roof_distance_mm: float
    contacts: tuple[Contact, ...]


@dataclass(frozen=True)
class Cover:
    name: str
    cover: str
    body: str
    region: Bounds
    opening_face: str
    nominal_clearance_mm: float
    fit_tolerance_mm: float
    min_wall_mm: float
    allowed_openings: tuple[Opening, ...]
    retention: Retention
    entry_depth_mm: float = 0.0
    entry_min_wall_mm: float = 0.0
    void_seeds: tuple[tuple[float, float, float], ...] = ()
    source_sha256: Mapping[str, str] = field(default_factory=dict)

    @property
    def sides(self) -> tuple[str, ...]:
        return tuple(f for f in FACES if face_axis(f) != face_axis(self.opening_face))


def _bad(where: str, value: Any, accepted: str) -> InvalidArgument:
    return InvalidArgument(where, value, [accepted], command="assembly")


def _block(value: Any, where: str, keys: tuple[str, ...]) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise _bad(where, value, "a mapping")
    unknown = set(value) - set(keys)
    if unknown:
        raise _bad(where, sorted(unknown), "keys: " + ", ".join(keys))
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _bad(where, value, "a non-empty string")
    return value


def _number(value: Any, where: str, *, zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _bad(where, value, "a finite number")
    out = float(value)
    if not math.isfinite(out) or out < 0 or (out == 0 and not zero):
        raise _bad(
            where,
            value,
            "a finite non-negative number" if zero else "a positive number",
        )
    return out


def _wall(value: Any, where: str) -> float:
    length = _number(value, where)
    if length <= 0.0001:
        raise _bad(where, value, "a length above the 0.0001 mm geometry tolerance")
    return length


def _bounds(value: Any, where: str) -> Bounds:
    block = _block(value, where, ("min", "max"))
    points: list[float] = []
    for key in ("min", "max"):
        point = block.get(key)
        if not isinstance(point, list) or len(point) != 3:
            raise _bad(f"{where}.{key}", point, "three finite coordinates")
        for coordinate in point:
            if (
                isinstance(coordinate, bool)
                or not isinstance(coordinate, (int, float))
                or not math.isfinite(coordinate)
            ):
                raise _bad(f"{where}.{key}", point, "three finite coordinates")
            points.append(float(coordinate))
    if any(points[i] >= points[i + 3] for i in range(3)):
        raise _bad(where, value, "min strictly below max on every axis")
    return (points[0], points[1], points[2], points[3], points[4], points[5])


def _face(value: Any, where: str, sides: tuple[str, ...] = FACES) -> str:
    if value not in sides:
        raise _bad(where, value, ", ".join(sides))
    return str(value)


def _part(value: Any, where: str, parts: Mapping[str, Any]) -> str:
    if not isinstance(value, str) or value not in parts:
        raise _bad(where, value, ", ".join(parts))
    return value


def _sequence(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise _bad(where, value, "a list")
    return value


def _openings(
    value: Any, where: str, parts: Mapping[str, Any], sides: tuple[str, ...]
) -> tuple[Opening, ...]:
    out = []
    for i, raw in enumerate(_sequence(value, where)):
        loc = f"{where}[{i}]"
        block = _block(raw, loc, ("face", "part", "zone", "clearance_mm", "reason"))
        out.append(
            Opening(
                _face(block.get("face"), f"{loc}.face", sides),
                _part(block.get("part"), f"{loc}.part", parts),
                _bounds(block.get("zone"), f"{loc}.zone"),
                _number(block.get("clearance_mm"), f"{loc}.clearance_mm", zero=True),
                _text(block.get("reason"), f"{loc}.reason"),
            )
        )
    return tuple(out)


def _contacts(value: Any, where: str, sides: tuple[str, ...]) -> tuple[Contact, ...]:
    out = []
    for i, raw in enumerate(_sequence(value, where)):
        loc = f"{where}[{i}]"
        block = _block(raw, loc, ("name", "face", "zone"))
        out.append(
            Contact(
                _text(block.get("name"), f"{loc}.name"),
                _face(block.get("face"), f"{loc}.face", sides),
                _bounds(block.get("zone"), f"{loc}.zone"),
            )
        )
    if not out or len({c.name for c in out}) != len(out):
        raise _bad(where, value, "at least one contact with unique names")
    return tuple(out)


def _retention(value: Any, where: str, sides: tuple[str, ...]) -> Retention:
    keys = (
        "mechanism",
        "min_interference_mm",
        "max_interference_mm",
        "min_contact_area_mm2",
        "min_backing_mm",
        "max_roof_distance_mm",
        "contacts",
    )
    block = _block(value, where, keys)
    if block.get("mechanism") != "friction_ribs":
        raise _bad(
            f"{where}.mechanism",
            block.get("mechanism"),
            "friction_ribs (a snap needs a positive catch; use mates[].snap and sweep)",
        )
    values = {key: _number(block.get(key), f"{where}.{key}") for key in keys[1:-1]}
    if values["max_interference_mm"] < values["min_interference_mm"]:
        raise _bad(where, value, "max_interference_mm >= min_interference_mm")
    return Retention(
        "friction_ribs",
        **values,
        contacts=_contacts(block.get("contacts"), f"{where}.contacts", sides),
    )


def _cover(value: Any, where: str, parts: Mapping[str, Any]) -> Cover:
    keys = (
        "name",
        "cover",
        "body",
        "region",
        "opening_face",
        "nominal_clearance_mm",
        "fit_tolerance_mm",
        "min_wall_mm",
        "allowed_openings",
        "retention",
        "entry_depth_mm",
        "entry_min_wall_mm",
        "void_seeds",
        "source_sha256",
    )
    block = _block(value, where, keys)
    cover = _part(block.get("cover"), f"{where}.cover", parts)
    body = _part(block.get("body"), f"{where}.body", parts)
    if cover == body:
        raise _bad(f"{where}.body", body, "a different part from cover")
    opening = _face(block.get("opening_face"), f"{where}.opening_face")
    sides = tuple(f for f in FACES if face_axis(f) != face_axis(opening))
    return Cover(
        _text(block.get("name"), f"{where}.name"),
        cover,
        body,
        _bounds(block.get("region"), f"{where}.region"),
        opening,
        _number(
            block.get("nominal_clearance_mm"),
            f"{where}.nominal_clearance_mm",
            zero=True,
        ),
        _number(block.get("fit_tolerance_mm"), f"{where}.fit_tolerance_mm", zero=True),
        _wall(block.get("min_wall_mm"), f"{where}.min_wall_mm"),
        _openings(
            block.get("allowed_openings", []), f"{where}.allowed_openings", parts, sides
        ),
        _retention(block.get("retention"), f"{where}.retention", sides),
        _number(block.get("entry_depth_mm", 0), f"{where}.entry_depth_mm", zero=True),
        _wall(
            block.get("entry_min_wall_mm", block.get("min_wall_mm")),
            f"{where}.entry_min_wall_mm",
        ),
        _seeds(block.get("void_seeds", []), f"{where}.void_seeds"),
        _source_hashes(block.get("source_sha256", {}), f"{where}.source_sha256", parts),
    )


def parse_covers(value: Any, parts: Mapping[str, Any]) -> tuple[Cover, ...]:
    if value is None:
        return ()
    out = tuple(
        _cover(v, f"covers[{i}]", parts)
        for i, v in enumerate(_sequence(value, "covers"))
    )
    if len({c.name for c in out}) != len(out):
        raise _bad("covers", value, "unique cover names")
    return out


def _seeds(value: Any, where: str) -> tuple[tuple[float, float, float], ...]:
    out = []
    for point in _sequence(value, where):
        if not isinstance(point, list) or len(point) != 3:
            raise _bad(
                where, value, "a list of three-coordinate points in enclosed air"
            )
        if any(
            isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not math.isfinite(v)
            for v in point
        ):
            raise _bad(where, value, "finite coordinates")
        out.append((float(point[0]), float(point[1]), float(point[2])))
    if not out:
        raise _bad(
            where,
            value,
            "at least one point in intended enclosed air; include every separate relief pocket",
        )
    return tuple(out)


def _source_hashes(
    value: Any, where: str, parts: Mapping[str, Any]
) -> Mapping[str, str]:
    block = _block(value, where, tuple(parts))
    for name, digest in block.items():
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise _bad(
                f"{where}.{name}",
                digest,
                "a lowercase SHA-256 of the external mesh file",
            )
    return dict(block)
