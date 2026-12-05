"""Synthetic tube clips and contracts for the `3d.functional/1` tests (no OpenSCAD, no committed STL).

The WEAK clip repeats `projects/parts/clip.scad` + `constants.scad` of the tube-clip project that passed its
snap-strain screen and still did not hold the tubes: 1.2 mm walls, bores 8.9 / 5.9 mm (tubes 9 / 6 mm), lip opening
half-angles 80 / 85 degrees, 0.6 mm-radius rounded lip tips, 0.3 mm root fillets, 10 mm wide. The real STL's
mid-height slice matches this polygon (area 104.47 mm2 against 104.47 mm2 from the real STL at Z = 1 mm).
The STRONG clip is the same design with narrower mouths (smaller opening half-angles), so each lip has to be pushed
aside by the tube: the geometry decides which of them holds, nothing here is tuned to an outcome.

Everything is plain millimetres, the tube axes are +Z (the print axis), the mouths face +X.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np
import trimesh
from shapely import affinity
from shapely.geometry import Point, Polygon, box
from shapely.ops import unary_union


@dataclass(frozen=True)
class ClipDims:
    """`constants.scad` of the tube-clip project (mm, degrees)."""

    tube_large: float = 9.0
    tube_small: float = 6.0
    diametral_interference: float = 0.10
    wall: float = 1.2
    back_thickness: float = 2.4
    back_relief: float = 0.8
    width: float = 10.0
    pitch_y: float = 8.5
    open_angle_large: float = 80.0
    open_angle_small: float = 85.0
    root_radius: float = 0.3
    slot_width: float = 3.2
    slot_length: float = 8.0
    slot_above_large: float = 10.5
    end_margin: float = 2.5

    @property
    def bore_large(self) -> float:
        return self.tube_large - self.diametral_interference

    @property
    def bore_small(self) -> float:
        return self.tube_small - self.diametral_interference

    @property
    def x_large(self) -> float:
        return self.back_thickness + self.bore_large / 2 + self.back_relief

    @property
    def x_small(self) -> float:
        return self.back_thickness + self.bore_small / 2 + self.back_relief

    @property
    def y_small(self) -> float:
        return self.bore_small / 2 + self.wall

    @property
    def y_large(self) -> float:
        return self.y_small + self.pitch_y

    @property
    def slot_y(self) -> float:
        return self.y_large + self.slot_above_large

    @property
    def height(self) -> float:
        return self.slot_y + self.slot_length / 2 + self.end_margin


WEAK = ClipDims()
# Same clip, a narrower large mouth (76 instead of 80 degrees): the lip tips sit closer to the mouth axis. Picked from
# a scan of the lip angle (see the handoff): 72 degrees and below breaks the 2 % strain allowance, 78 and above holds
# less than the load x SF. The small band is unchanged: at 85 degrees it already holds 3x the load.
STRONG = replace(WEAK, open_angle_large=76.0)


def _band(bore: float, half_angle: float, wall: float) -> Polygon:
    """One C-band: a ring of `wall` thickness open over +-`half_angle` about +X, lips ending in round tips."""
    ri = bore / 2
    rm = ri + wall / 2
    ro = ri + wall
    ring = Point(0, 0).buffer(ro, 30).difference(Point(0, 0).buffer(ri, 30))
    angles = np.arange(-math.floor(half_angle), math.floor(half_angle) + 1)
    wedge = Polygon(
        [(0.0, 0.0)]
        + [
            (100 * math.cos(math.radians(t)), 100 * math.sin(math.radians(t)))
            for t in angles
        ]
    )
    tips = [
        Point(
            rm * math.cos(math.radians(s * half_angle)),
            rm * math.sin(math.radians(s * half_angle)),
        ).buffer(wall / 2, 12)
        for s in (-1, 1)
    ]
    return unary_union([ring.difference(wedge), *tips])


def clip_polygon(dims: ClipDims = WEAK) -> Polygon:
    """The XY profile of the double clip: rounded back plate + two bands, closed with the root fillets."""
    plate = box(0.6, 0.6, dims.back_thickness - 0.6, dims.height - 0.6).buffer(0.6, 12)
    large = affinity.translate(
        _band(dims.bore_large, dims.open_angle_large, dims.wall),
        dims.x_large,
        dims.y_large,
    )
    small = affinity.translate(
        _band(dims.bore_small, dims.open_angle_small, dims.wall),
        dims.x_small,
        dims.y_small,
    )
    body = unary_union([plate, large, small])
    return body.buffer(dims.root_radius, 16).buffer(
        -dims.root_radius, join_style="mitre"
    )


def extrude(polygon: Polygon, width: float) -> trimesh.Trimesh:
    """The polygon extruded `width` mm along +Z (Z = print axis = tube axis)."""
    return trimesh.creation.extrude_polygon(polygon, width)


def clip_mesh(dims: ClipDims = WEAK, *, slot: bool = False) -> trimesh.Trimesh:
    """The clip solid. `slot=True` adds the vertical screw slot through the back plate (not prismatic along Z)."""
    mesh = extrude(clip_polygon(dims), dims.width)
    if not slot:
        return mesh
    half = (dims.slot_length - dims.slot_width) / 2
    ends = []
    for y in (dims.slot_y - half, dims.slot_y + half):
        cyl = trimesh.creation.cylinder(
            radius=dims.slot_width / 2, height=dims.back_thickness + 2, sections=48
        )
        cyl.apply_transform(
            trimesh.transformations.rotation_matrix(math.pi / 2, [0, 1, 0])
        )
        cyl.apply_translation([dims.back_thickness / 2, y, dims.width / 2])
        ends.append(cyl)
    cutter = trimesh.convex.convex_hull(np.vstack([e.vertices for e in ends]))
    return trimesh.boolean.difference([mesh, cutter], engine="manifold")


def flat_cradle_mesh(width: float = 10.0) -> trimesh.Trimesh:
    """A plate with a half-open cradle for a 9 mm tube: it does not wrap the tube, so nothing retains it."""
    ri, wall = 4.45, 1.2
    ring = Point(0, 0).buffer(ri + wall, 30).difference(Point(0, 0).buffer(ri, 30))
    wedge = Polygon(
        [(0, 0)]
        + [
            (100 * math.cos(math.radians(t)), 100 * math.sin(math.radians(t)))
            for t in range(-100, 101)
        ]
    )
    cradle = affinity.translate(ring.difference(wedge), 7.65, 6.0)
    plate = box(0, 0, 2.4, 12.0)
    return extrude(unary_union([plate, cradle]).buffer(0.2).buffer(-0.2), width)


def cantilever_mesh(
    length: float = 20.0, thickness: float = 2.0, width: float = 1.0
) -> trimesh.Trimesh:
    """A rectangular bar along +X from x = 0 (to be clamped there), `thickness` along Y, `width` along Z."""
    return extrude(box(0.0, 0.0, length, thickness), width)


PLA_NOTE = (
    "owner SPEC.md 2026-11-30: outer diameter 9 mm (photo, not a caliper measurement)"
)


def contract_doc(
    *,
    clip_mesh_path: str = "print/clip.stl",
    dims: ClipDims = WEAK,
    force_n: float = 5.0,
    safety_factor: float = 2.0,
    max_insertion_force_n: float = 60.0,
    tolerance_mm: float | None = None,
    mounts: tuple[str, str] = ("c_clip", "c_clip"),
    print_axis: str = "Z",
    friction: tuple[float, float] = (0.15, 0.3),
    expected_opening_mm: float | None = None,
) -> dict[str, Any]:
    """A valid `3d.functional/1` document for the double clip: two tubes, one outward load per tube."""

    def tube(name: str, diameter: float, x: float, y: float) -> dict[str, Any]:
        prim: dict[str, Any] = {
            "shape": "cylinder",
            "diameter_mm": diameter,
            "axis": [0, 0, 1],
            "centre_mm": [x, y, dims.width / 2],
            "source": f"{PLA_NOTE}; {name}",
        }
        out: dict[str, Any] = {"primitive": prim}
        if tolerance_mm is not None:
            out["tolerance_mm"] = tolerance_mm
        return out

    def mate(
        name: str, counterpart: str, mount: str, opening: float | None
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": name,
            "part": "clip",
            "counterpart": counterpart,
            "mount": mount,
            "insertion": {"direction": [-1, 0, 0]},
            "fixed": {"side": [-1, 0, 0], "depth_mm": dims.back_thickness},
            "loads": [
                {
                    "name": "outward",
                    "kind": "extraction",
                    "direction": [1, 0, 0],
                    "force_n": force_n,
                }
            ],
            "limits": {
                "safety_factor": safety_factor,
                "max_insertion_force_n": max_insertion_force_n,
            },
            "friction": {"retention": friction[0], "insertion": friction[1]},
        }
        if opening is not None:
            out["expected_opening_mm"] = opening
        return out

    return {
        "schema": "3d.functional/1",
        "name": "tube-clip",
        "material": "PLA",
        "print": {"axis": print_axis},
        "assumptions": [
            "5 N total outward load (owner SPEC.md); each tube is checked against the whole load, SF >= 2"
        ],
        "parts": {
            "clip": {
                "kind": "clip",
                "mesh": clip_mesh_path,
                "mates": ["large_tube", "small_tube"],
            }
        },
        "counterparts": {
            "tube_large": tube(
                "large tube", dims.tube_large, dims.x_large, dims.y_large
            ),
            "tube_small": tube(
                "small tube", dims.tube_small, dims.x_small, dims.y_small
            ),
        },
        "mates": [
            mate("large_tube", "tube_large", mounts[0], expected_opening_mm),
            mate("small_tube", "tube_small", mounts[1], None),
        ],
    }


def write_project(
    root: Path,
    doc: dict[str, Any] | None = None,
    *,
    mesh: trimesh.Trimesh | None = None,
    project_kind: str | None = "clip",
    functional_key: bool = True,
) -> Path:
    """A project directory: `3d.yaml`, `functional.yaml`, `print/clip.stl`. Returns the directory."""
    import yaml

    root.mkdir(parents=True, exist_ok=True)
    (root / "print").mkdir(exist_ok=True)
    (mesh if mesh is not None else clip_mesh()).export(root / "print" / "clip.stl")
    (root / "functional.yaml").write_text(
        yaml.safe_dump(doc if doc is not None else contract_doc()), encoding="utf-8"
    )
    part: dict[str, Any] = {"file": "parts/clip.scad", "tags": ["functional"]}
    if project_kind is not None:
        part["kind"] = project_kind
    project: dict[str, Any] = {
        "project": {"name": "tube-clip", "material": "PLA"},
        "parts": {"clip": part},
    }
    if functional_key:
        project["functional"] = "functional.yaml"
    (root / "3d.yaml").write_text(yaml.safe_dump(project), encoding="utf-8")
    return root
