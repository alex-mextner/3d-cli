"""planar.py — the planar view of a prismatic part: cross-section, prismatic check, mesh, seat gap, mouth width.

WHAT: a part that is an extrusion along the tube axis is judged on its cross-section. `axis_frame` rotates meshes so
  the tube axis is local +Z; `part_section` slices the part at several heights, requires the slices to agree inside the
  mate window (otherwise the bending is not planar and the 2D backend refuses: `Unsupported("NOT_PRISMATIC")`), and
  returns the mid-plane polygon; `triangulate` meshes it for the FE backend; `seat_gap` and `free_passage_width`
  measure the interference at the seat and the mouth of the part straight from the polygon; `counterpart_circle`
  fits the circle of a counterpart mesh.
INVARIANTS:
  - The section comes from the mesh, never from a declared scalar.
  - The mate window (counterpart radius + `WINDOW_MARGIN_MM`) is where the slices must agree. A screw slot in the back
    plate far from the tube does not matter; a pocket in an arm does. Material outside the window that the mid-plane
    cuts off (an island) is dropped and counted in the report.
  - The mesh must cover the polygon area within `AREA_TOLERANCE`, else `Unsupported("MESH_QUALITY")`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import shapely
import trimesh
from scipy.spatial import Delaunay
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from assembly.vec import rotation_taking
from functional.model import Unsupported

WINDOW_MARGIN_MM = 3.0
PRISMATIC_TOLERANCE = 2e-3  # slices may differ by this fraction of the in-window area (STL tessellation noise)
AREA_TOLERANCE = 0.01  # mesh area vs polygon area
LEVELS = (
    0.107,
    0.293,
    0.503,
    0.709,
    0.887,
)  # slice heights as fractions of the extent, off the usual vertex planes
CIRCLE_TOLERANCE_MM = (
    0.02  # a counterpart section is a circle when its rms deviation is below this
)
DENSIFY_MM = (
    0.02  # spacing of the boundary samples used for the passage and circle measurements
)


@dataclass(frozen=True)
class AxisFrame:
    """Rotation from the world frame to the local one where the tube axis is +Z."""

    rotation: Any  # np.ndarray (3, 3)

    def vector(self, v: Sequence[float]) -> Any:
        return self.rotation @ np.asarray(v, dtype=float)

    def point(self, p: Sequence[float]) -> Any:
        return self.rotation @ np.asarray(p, dtype=float)

    def mesh(self, mesh: trimesh.Trimesh) -> trimesh.Trimesh:
        return trimesh.Trimesh(
            np.asarray(mesh.vertices) @ self.rotation.T, mesh.faces, process=False
        )


def axis_frame(axis: Sequence[float]) -> AxisFrame:
    unit = np.asarray(axis, dtype=float)
    unit = unit / np.linalg.norm(unit)
    rows = rotation_taking(
        (float(unit[0]), float(unit[1]), float(unit[2])), (0.0, 0.0, 1.0)
    )
    return AxisFrame(np.array(rows, dtype=float))


@dataclass(frozen=True)
class Section:
    polygon: Any  # shapely Polygon (local XY, mm); empty when the part has no material inside the window
    width_mm: float  # the part's extent along the tube axis
    z_mm: float  # the height of the mid-plane slice
    dropped_islands: int
    dropped_area_mm2: float
    prismatic_error: (
        float  # worst fraction of the in-window area that differs between two slices
    )


def _slice(mesh: trimesh.Trimesh, z: float) -> Any:
    section = mesh.section(plane_origin=[0.0, 0.0, z], plane_normal=[0.0, 0.0, 1.0])
    if section is None:
        return Polygon()
    shift = np.eye(4)
    shift[2, 3] = -z
    planar_path, _ = section.to_2D(to_2D=shift)
    polygons = list(planar_path.polygons_full)
    return unary_union(polygons) if polygons else Polygon()


def _components(geometry: Any) -> list[Any]:
    return [
        g
        for g in getattr(geometry, "geoms", [geometry])
        if not g.is_empty and g.area > 0.0
    ]


def part_section(
    mesh: trimesh.Trimesh,
    centre: Sequence[float],
    radius: float,
    *,
    margin: float = WINDOW_MARGIN_MM,
) -> Section:
    """The mid-plane polygon of a part in the local frame, after the prismatic check inside the mate window."""
    if not mesh.is_watertight:
        raise Unsupported(
            "BAD_MESH",
            "the part mesh is not watertight: its cross-section is not defined",
        )
    z0, z1 = float(mesh.bounds[0][2]), float(mesh.bounds[1][2])
    extent = z1 - z0
    if extent <= 0.0:
        raise Unsupported("BAD_MESH", "the part mesh has no extent along the tube axis")
    levels = [z0 + f * extent for f in LEVELS]
    slices = [_slice(mesh, z) for z in levels]
    mid = slices[LEVELS.index(0.503)]
    window = Point(float(centre[0]), float(centre[1])).buffer(radius + margin, 64)
    mid_window = mid.intersection(window)
    if mid_window.is_empty:
        return Section(Polygon(), extent, levels[2], 0, 0.0, 0.0)
    error = max(
        float(s.intersection(window).symmetric_difference(mid_window).area)
        for s in slices
    )
    error /= float(mid_window.area)
    if error > PRISMATIC_TOLERANCE:
        raise Unsupported(
            "NOT_PRISMATIC",
            f"the cross-section changes along the tube axis inside the mate window ({error * 100:.1f} % of its "
            "area differs between slices): bending out of the layer plane needs the interlayer model, "
            "which the 2D backend does not have",
        )
    inside = [c for c in _components(mid) if c.intersects(window)]
    if len(inside) > 1:
        raise Unsupported(
            "MULTIPLE_BODIES",
            f"the section has {len(inside)} separate bodies inside the mate window",
        )
    outside = [c for c in _components(mid) if not c.intersects(window)]
    return Section(
        inside[0],
        extent,
        levels[2],
        len(outside),
        float(sum(c.area for c in outside)),
        error,
    )


# ----------------------------------------------------------------------------- measurements on the polygon
def _boundary_points(polygon: Any, spacing: float) -> Any:
    dense = shapely.segmentize(polygon, spacing)
    rings = [dense.exterior, *dense.interiors] if dense.geom_type == "Polygon" else []
    return np.vstack([np.asarray(r.coords) for r in rings])


def seat_gap(polygon: Any, centre: Sequence[float], radius: float) -> float:
    """Signed gap between a circle and the part: negative is interference (how deep the circle sits in material)."""
    p = Point(float(centre[0]), float(centre[1]))
    distance = (
        -float(polygon.exterior.distance(p))
        if polygon.contains(p)
        else float(polygon.distance(p))
    )
    return distance - radius


def free_passage_width(
    polygon: Any, centre: Sequence[float], direction: Sequence[float]
) -> float:
    """Widest circle that leaves the seat along `direction` without touching the part (math.inf: nothing is ahead)."""
    d = np.asarray(direction, dtype=float)
    d = d / np.linalg.norm(d)
    normal = np.array([-d[1], d[0]])
    rel = _boundary_points(polygon, DENSIFY_MM) - np.asarray(centre, dtype=float)
    ahead = rel[rel @ d >= 0.0]
    if len(ahead) == 0:
        return math.inf
    return 2.0 * float(np.min(np.abs(ahead @ normal)))


def counterpart_circle(
    mesh: trimesh.Trimesh, hint: Sequence[float]
) -> tuple[tuple[float, float], float, float]:
    """(centre, radius, rms error) of the circle the counterpart mesh makes at mid-height, nearest to `hint`."""
    z0, z1 = float(mesh.bounds[0][2]), float(mesh.bounds[1][2])
    mid = _slice(mesh, 0.5 * (z0 + z1))
    near = sorted(
        _components(mid),
        key=lambda c: float(c.distance(Point(float(hint[0]), float(hint[1])))),
    )
    if not near:
        raise Unsupported(
            "NOT_CIRCULAR", "the counterpart mesh has no cross-section at mid-height"
        )
    pts = _boundary_points(near[0], DENSIFY_MM)
    # Kasa fit: |p|^2 = 2 c.p + (r^2 - |c|^2) is linear in (c, r^2 - |c|^2)
    a = np.column_stack([2.0 * pts, np.ones(len(pts))])
    sol = np.linalg.lstsq(a, (pts**2).sum(axis=1), rcond=None)[0]
    centre = sol[:2]
    radius = float(math.sqrt(max(sol[2] + float(centre @ centre), 0.0)))
    rms = float(np.sqrt(np.mean((np.linalg.norm(pts - centre, axis=1) - radius) ** 2)))
    if rms > CIRCLE_TOLERANCE_MM:
        raise Unsupported(
            "NOT_CIRCULAR",
            f"the counterpart section is not a circle (rms deviation {rms:.3f} mm): the 2D backend moves a rigid circle",
        )
    return (float(centre[0]), float(centre[1])), radius, rms


# ----------------------------------------------------------------------------------------- triangulation
@dataclass(frozen=True)
class TriMesh:
    points: Any  # (n, 2)
    triangles: Any  # (m, 3) vertex indices
    h: float
    area: float
    min_angle_deg: float


CORNER_DEG = 25.0  # a vertex that turns the boundary by more than this is a corner: it is kept, not resampled


def _resampled_ring(coords: Any, spacing: float) -> Any:
    """The ring resampled every `spacing` mm along its length, corners kept exactly."""
    pts = np.asarray(coords)[:-1]
    before, after = pts - np.roll(pts, 1, axis=0), np.roll(pts, -1, axis=0) - pts
    cross = before[:, 0] * after[:, 1] - before[:, 1] * after[:, 0]
    turn = np.degrees(np.abs(np.arctan2(cross, (before * after).sum(axis=1))))
    corners = np.flatnonzero(turn > CORNER_DEG)
    start = int(corners[0]) if len(corners) else 0
    pts = np.roll(pts, -start, axis=0)
    corner_idx = [int(c - start) % len(pts) for c in corners] if len(corners) else [0]
    corner_idx = sorted(set(corner_idx)) + [len(pts)]
    ring = np.vstack([pts, pts[:1]])
    out: list[Any] = []
    for lo, hi in zip(corner_idx[:-1], corner_idx[1:], strict=True):
        span = ring[lo : hi + 1]
        arc = np.concatenate(
            [[0.0], np.cumsum(np.linalg.norm(np.diff(span, axis=0), axis=1))]
        )
        n = max(1, math.ceil(float(arc[-1]) / spacing))
        t = np.linspace(0.0, arc[-1], n + 1)[:-1]
        out.append(
            np.column_stack(
                [np.interp(t, arc, span[:, 0]), np.interp(t, arc, span[:, 1])]
            )
        )
    return np.vstack(out)


def _interior_lattice(polygon: Any, h: float) -> Any:
    minx, miny, maxx, maxy = polygon.bounds
    rows = np.arange(miny, maxy + h, h * math.sqrt(3.0) / 2.0)
    pts = []
    for i, y in enumerate(rows):
        xs = np.arange(minx + (h / 2.0 if i % 2 else 0.0), maxx + h, h)
        pts.append(np.column_stack([xs, np.full_like(xs, y)]))
    lattice = np.vstack(pts)
    core = polygon.buffer(-0.6 * h)
    if core.is_empty:
        return np.zeros((0, 2))
    return lattice[shapely.contains_xy(core, lattice[:, 0], lattice[:, 1])]


def _min_angle_deg(points: Any, triangles: Any) -> float:
    a, b, c = (points[triangles[:, i]] for i in range(3))
    angles = []
    for p, q, r in ((a, b, c), (b, c, a), (c, a, b)):
        u, v = q - p, r - p
        cos = (u * v).sum(axis=1) / (
            np.linalg.norm(u, axis=1) * np.linalg.norm(v, axis=1)
        )
        angles.append(np.degrees(np.arccos(np.clip(cos, -1.0, 1.0))))
    return float(np.min(angles))


def triangulate(polygon: Any, h: float) -> TriMesh:
    """A Delaunay triangulation: the boundary resampled every h/2 (corners kept) plus a staggered lattice of step h."""
    simple = polygon.simplify(1e-4, preserve_topology=True)
    resampled = [
        _resampled_ring(r.coords, 0.5 * h) for r in (simple.exterior, *simple.interiors)
    ]
    boundary = np.vstack(resampled)
    pts = np.vstack([boundary, _interior_lattice(simple, h)])
    tri = Delaunay(pts).simplices
    # the FE domain is the polygon of the resampled boundary: its chords are the element edges, so a chord across a
    # concave arc must count as inside
    grown = Polygon(resampled[0], resampled[1:]).buffer(1e-7)
    keep = np.ones(len(tri), dtype=bool)
    centroids = pts[tri].mean(axis=1)
    keep &= shapely.contains_xy(grown, centroids[:, 0], centroids[:, 1])
    for i, j in ((0, 1), (1, 2), (2, 0)):
        mid = 0.5 * (pts[tri[:, i]] + pts[tri[:, j]])
        keep &= shapely.contains_xy(grown, mid[:, 0], mid[:, 1])
    tri = tri[keep]
    p0, p1, p2 = (pts[tri[:, i]] for i in range(3))
    area = float(
        0.5
        * np.abs(
            (p1[:, 0] - p0[:, 0]) * (p2[:, 1] - p0[:, 1])
            - (p2[:, 0] - p0[:, 0]) * (p1[:, 1] - p0[:, 1])
        ).sum()
    )
    if abs(area - polygon.area) / polygon.area > AREA_TOLERANCE:
        raise Unsupported(
            "MESH_QUALITY",
            f"the triangulation covers {area:.2f} mm2 of a {polygon.area:.2f} mm2 section "
            f"(more than {AREA_TOLERANCE * 100:g} % off): the 2D mesh is not trustworthy",
        )
    used = np.unique(tri)
    if len(used) != len(
        pts
    ):  # drop nodes no triangle uses (renumber), they would make the stiffness singular
        remap = -np.ones(len(pts), dtype=int)
        remap[used] = np.arange(len(used))
        pts, tri = pts[used], remap[tri]
    return TriMesh(pts, tri, h, area, _min_angle_deg(pts, tri))
