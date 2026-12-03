"""Prove specified air pockets stay enclosed after sealing the intended mouth.

Real mating solids, expanded only by the declared fit uncertainty, seal occupied
ports. A void seed is a geometric requirement, never an allowed-hole mask.
"""

from __future__ import annotations

from typing import Any

import manifold3d as m3

from assembly.cover_spec import Bounds, Cover, face_axis
from assembly.scene import Scene, box_solid, solid_box

EPS = 1e-4


def _mouth(contract: Cover, bounds: Bounds) -> m3.Manifold:
    lo, hi = list(bounds[:3]), list(bounds[3:])
    axis = face_axis(contract.opening_face)
    plane = contract.region[axis + (3 if contract.opening_face[0] == "+" else 0)]
    lo[axis], hi[axis] = plane - 0.01, plane + 0.01
    return box_solid(lo, hi)


def _material(scene: Scene, contract: Cover, bounds: Bounds) -> m3.Manifold:
    solid = scene.body(contract.cover).solid() + _mouth(contract, bounds)
    gap = contract.nominal_clearance_mm + contract.fit_tolerance_mm
    names = {contract.body, *(opening.part for opening in contract.allowed_openings)}
    domain = box_solid(bounds[:3], bounds[3:])
    for name in names:
        mate = scene.body(name).solid() ^ domain
        if gap > 0:
            mate = mate.minkowski_sum(
                m3.Manifold.cube((2 * gap, 2 * gap, 2 * gap), True)
            )
        solid += mate
    return solid


def _inside(solid: m3.Manifold, point: tuple[float, float, float]) -> bool:
    bounds = solid_box(solid)
    if any(point[i] < bounds[i] or point[i] > bounds[i + 3] for i in range(3)):
        return False
    endpoint = (bounds[3] + 2, point[1] + 0.131, point[2] + 0.217)
    distances = sorted(hit.distance for hit in solid.ray_cast(point, endpoint))
    unique = [
        d for i, d in enumerate(distances) if i == 0 or d - distances[i - 1] > 1e-8
    ]
    return len(unique) % 2 == 1


def _external(solid: m3.Manifold, bounds: Bounds) -> bool:
    actual = solid_box(solid)
    return any(abs(actual[i] - bounds[i]) <= EPS for i in range(6))


def check_voids(scene: Scene, contract: Cover) -> list[dict[str, Any]]:
    if not contract.void_seeds:
        return []
    raw = solid_box(scene.body(contract.cover).solid())
    bounds: Bounds = (
        raw[0] - 2,
        raw[1] - 2,
        raw[2] - 2,
        raw[3] + 2,
        raw[4] + 2,
        raw[5] + 2,
    )
    material = _material(scene, contract, bounds)
    components = (box_solid(bounds[:3], bounds[3:]) - material).decompose()
    return [
        _seed_report(seed, material, components, bounds) for seed in contract.void_seeds
    ]


def _seed_report(
    seed: tuple[float, float, float],
    material: m3.Manifold,
    components: list[m3.Manifold],
    bounds: Bounds,
) -> dict[str, Any]:
    if _inside(material, seed):
        return {
            "seed": seed,
            "status": "fail",
            "reason": "seed is inside solid or declared mating-fit allowance",
        }
    containing = [component for component in components if _inside(component, seed)]
    if len(containing) != 1:
        return {
            "seed": seed,
            "status": "fail",
            "reason": "seed is outside the checked domain or on an ambiguous boundary",
        }
    connected = _external(containing[0], bounds)
    return {
        "seed": seed,
        "status": "fail" if connected else "pass",
        "reason": "void connects to exterior air"
        if connected
        else "void is enclosed after intended mouth/occupied-port sealing",
        "void_volume_mm3": round(containing[0].volume(), 5),
    }
