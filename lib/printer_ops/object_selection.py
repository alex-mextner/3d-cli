"""Exact firmware object selection. Pure data; never sends printer commands."""

from __future__ import annotations
from dataclasses import dataclass
import math
from typing import Any

Polygon = tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class ObjectSelection:
    objects: tuple[tuple[str, Polygon], ...]
    excluded_names: tuple[str, ...] = ()

    @property
    def active_names(self) -> tuple[str, ...]:
        return tuple(n for n, _ in self.objects if n not in self.excluded_names)

    @property
    def active_polygons(self) -> tuple[Polygon, ...]:
        return tuple(p for n, p in self.objects if n not in self.excluded_names and p)

    @property
    def excluded_polygons(self) -> tuple[Polygon, ...]:
        return tuple(p for n, p in self.objects if n in self.excluded_names and p)

    @property
    def all_polygons(self) -> tuple[Polygon, ...]:
        return tuple(p for _, p in self.objects if p)

    @property
    def all_excluded(self) -> bool:
        return bool(self.objects) and not self.active_names


def _polygon(raw: Any) -> Polygon:
    if raw is None or raw == []:
        return ()
    if not isinstance(raw, list) or not 3 <= len(raw) <= 4096:
        raise ValueError("object polygon is not a bounded polygon")
    points = []
    for point in raw:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("object point must have two coordinates")
        if any(
            isinstance(x, bool)
            or not isinstance(x, (int, float))
            or not math.isfinite(x)
            for x in point
        ):
            raise ValueError("non-finite object coordinate")
        points.append((float(point[0]), float(point[1])))
    if len(set(points)) < 3:
        raise ValueError("object polygon has fewer than three distinct points")
    return tuple(points)


def parse_selection(raw: Any) -> ObjectSelection:
    """Require explicit exclusions; malformed/missing intent is UNKNOWN, not healthy."""
    if not isinstance(raw, dict):
        raise ValueError("missing object selection")
    records, excluded = raw.get("objects"), raw.get("excluded_objects")
    if not isinstance(records, list) or len(records) > 4096:
        raise ValueError("missing or oversized object list")
    if not isinstance(excluded, list) or any(
        not isinstance(n, str) or not n for n in excluded
    ):
        raise ValueError("missing or malformed excluded_objects")
    out = []
    for record in records:
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("name"), str)
            or not record["name"]
        ):
            raise ValueError("object name is missing")
        out.append((record["name"], _polygon(record.get("polygon"))))
    names = [n for n, _ in out]
    if len(names) != len(set(names)) or not set(excluded).issubset(names):
        raise ValueError("duplicate object or unknown excluded name")
    if excluded and any(not p for _, p in out):
        raise ValueError("cannot localise exclusion without all object polygons")
    return ObjectSelection(tuple(sorted(out)), tuple(sorted(set(excluded))))
