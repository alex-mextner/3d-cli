"""Measure cover coverage and supported friction contacts from posed solids.

Scope: rectangular shrouds with a convex (possibly sloped) roof. The convex
envelope of the cover and required body region defines complete side walls from
the mouth to the roof. A bounding box alone cannot detect a missing side/window.
Geometry PASS never proves insertion force, pull-off force or printed retention.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import manifold3d as m3
import numpy as np

from assembly.cover_spec import Bounds, Contact, Cover, Opening, face_axis
from assembly.scene import Scene, box_solid, crop, solid_box
from errors import MissingDependency

AREA_EPS = 1e-4
VOLUME_EPS = 1e-5
LENGTH_EPS = 1e-4


def _projection(solid: m3.Manifold, axis: int) -> m3.CrossSection:
    rotations = ((0, 90, 0), (90, 0, 0), (0, 0, 0))
    projected = solid.rotate(rotations[axis]).project()
    return m3.CrossSection(projected.to_polygons(), m3.FillRule.Positive)


def _plane(contract: Cover, face: str) -> float:
    axis = face_axis(face)
    return contract.region[axis + (3 if face[0] == "+" else 0)]


def _wall_band(contract: Cover, face: str, envelope: m3.Manifold) -> m3.Manifold:
    axis = face_axis(face)
    open_axis = face_axis(contract.opening_face)
    lo, hi = list(contract.region[:3]), list(contract.region[3:])
    bounds = solid_box(envelope)
    lo[open_axis], hi[open_axis] = bounds[open_axis], bounds[open_axis + 3]
    mouth = contract.region[open_axis + (3 if contract.opening_face[0] == "+" else 0)]
    if contract.opening_face[0] == "+":
        hi[open_axis] = mouth
    else:
        lo[open_axis] = mouth
    gap = contract.nominal_clearance_mm + contract.fit_tolerance_mm
    sign = 1 if face[0] == "+" else -1
    edge = _plane(contract, face) + sign * gap
    lo[axis], hi[axis] = sorted((edge, edge + sign * contract.min_wall_mm))
    full_height = envelope ^ box_solid(lo, hi)
    lo[open_axis] = contract.region[open_axis]
    hi[open_axis] = contract.region[open_axis + 3]
    return full_height + box_solid(lo, hi)


def _opening_shadow(
    scene: Scene, opening: Opening, band: m3.Manifold
) -> m3.CrossSection:
    occupied = crop(scene.body(opening.part).solid(), opening.zone) ^ band
    shadow = _projection(occupied, face_axis(opening.face))
    if shadow.area() <= AREA_EPS:
        return shadow
    # zone selects real nominal component material. Re-clipping the expanded
    # shadow to its nominal bounds would erase the expressly allowed clearance.
    # Sub-millimetre default circles collapse to four segments (bevelled
    # corners), incorrectly rejecting a diagonal clearance within the radius.
    return shadow.offset(opening.clearance_mm, circular_segments=64)


def _coverage(scene: Scene, contract: Cover) -> list[dict[str, Any]]:
    cover = scene.body(contract.cover).solid()
    envelope = (cover + box_solid(contract.region[:3], contract.region[3:])).hull()
    reports = []
    for face in contract.sides:
        axis = face_axis(face)
        band = _wall_band(contract, face, envelope)
        expected = _projection(band, axis)
        missing = _missing_wall(contract, face, band, cover)
        exemptions, opening_reports = _opening_allowances(
            scene, contract, face, band, expected
        )
        required = expected - exemptions
        uncovered = missing - exemptions
        significant = uncovered.offset(-LENGTH_EPS)
        empty_opening = any(r["status"] == "fail" for r in opening_reports)
        ok = (
            required.area() > AREA_EPS
            and significant.area() <= AREA_EPS
            and not empty_opening
        )
        reports.append(
            {
                "face": face,
                "status": "pass" if ok else "fail",
                "required_wall_area_mm2": round(required.area(), 5),
                "missing_wall_area_mm2": round(uncovered.area(), 5),
                "significant_missing_wall_area_mm2": round(significant.area(), 5),
                "geometry_tolerance_mm": LENGTH_EPS,
                "exempt_area_mm2": round(exemptions.area(), 5),
                "min_wall_mm": contract.min_wall_mm,
                "nominal_body_clearance_mm": contract.nominal_clearance_mm,
                "fit_tolerance_mm": contract.fit_tolerance_mm,
                "entry_depth_mm": contract.entry_depth_mm,
                "entry_min_wall_mm": contract.entry_min_wall_mm,
                "openings": opening_reports,
                "reason": "continuous wall to roof"
                if ok
                else "wall absent/thin or unoccupied opening",
            }
        )
    return reports


def _roof_distance(
    scene: Scene, contract: Cover, contact: Contact, center: Any
) -> tuple[float | None, Any]:
    axis = face_axis(contact.face)
    open_axis = face_axis(contract.opening_face)
    outward = 1 if contact.face[0] == "+" else -1
    closing = -1 if contract.opening_face[0] == "+" else 1
    start = np.asarray(center, dtype=float).copy()
    start[axis] -= outward * (
        2 * contract.retention.min_backing_mm + contract.retention.max_interference_mm
    )
    direction = np.zeros(3)
    direction[open_axis] = closing
    hits, _, _ = scene.body(contract.cover).mesh.ray.intersects_location(
        [start], [direction], multiple_hits=True
    )
    distances = [(float(np.dot(hit - start, direction)), hit) for hit in hits]
    forward = [(distance, hit) for distance, hit in distances if distance > LENGTH_EPS]
    if not forward:
        return None, None
    return min(forward, key=lambda row: row[0])


def _backing_box(contract: Cover, contact: Contact, center: Any, roof: Any) -> Bounds:
    thickness = contract.retention.min_backing_mm
    lo, hi = list(center - thickness / 2), list(center + thickness / 2)
    axis = face_axis(contact.face)
    open_axis = face_axis(contract.opening_face)
    outward = 1 if contact.face[0] == "+" else -1
    edge = _plane(contract, contact.face) + outward * (
        contract.nominal_clearance_mm + contract.fit_tolerance_mm
    )
    lo[axis], hi[axis] = sorted((edge, edge + outward * thickness))
    lo[open_axis], hi[open_axis] = sorted((center[open_axis], roof[open_axis]))
    return (lo[0], lo[1], lo[2], hi[0], hi[1], hi[2])


def _contact(scene: Scene, contract: Cover, contact: Contact) -> dict[str, Any]:
    cover = scene.body(contract.cover).solid()
    overlap = crop(cover ^ scene.body(contract.body).solid(), contact.zone)
    result: dict[str, Any] = {
        "name": contact.name,
        "face": contact.face,
        "status": "fail",
    }
    if overlap.is_empty() or overlap.volume() <= VOLUME_EPS:
        return {**result, "reason": "no actual cover/body interference in contact zone"}
    bounds = solid_box(overlap)
    axis = face_axis(contact.face)
    depth = bounds[axis + 3] - bounds[axis]
    area = _projection(overlap, axis).area()
    center = (np.asarray(bounds[:3]) + np.asarray(bounds[3:])) / 2
    roof_distance, roof = _roof_distance(scene, contract, contact, center)
    backing_missing = None
    if roof is not None:
        backing = _backing_box(contract, contact, center, roof)
        backing_missing = (box_solid(backing[:3], backing[3:]) - cover).volume()
    limits = contract.retention
    checks = {
        "interference": limits.min_interference_mm - LENGTH_EPS
        <= depth
        <= limits.max_interference_mm + LENGTH_EPS,
        "contact_area": area + AREA_EPS >= limits.min_contact_area_mm2,
        "roof_distance": roof_distance is not None
        and roof_distance <= limits.max_roof_distance_mm + LENGTH_EPS,
        "continuous_backing": backing_missing is not None
        and backing_missing <= VOLUME_EPS,
    }
    failed = [name for name, passed in checks.items() if not passed]
    return {
        **result,
        "status": "fail" if failed else "pass",
        "reason": ", ".join(failed)
        if failed
        else "actual interference backed by a continuous wall to roof",
        "interference_mm": round(depth, 5),
        "contact_area_mm2": round(area, 5),
        "overlap_volume_mm3": round(overlap.volume(), 5),
        "roof_distance_mm": None if roof_distance is None else round(roof_distance, 5),
        "missing_backing_mm3": None
        if backing_missing is None
        else round(backing_missing, 5),
    }


def _provenance(scene: Scene, name: str) -> dict[str, Any]:
    body = scene.body(name)
    digest = hashlib.sha256()
    digest.update(np.asarray(body.mesh.vertices, dtype="<f8").tobytes())
    digest.update(np.asarray(body.mesh.faces, dtype="<i8").tobytes())
    source = Path(body.source)
    return {
        "part": name,
        "source": body.source,
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()
        if source.is_file()
        else None,
        "posed_mesh_sha256": digest.hexdigest(),
        "pose": body.spec.pose,
        "role": body.spec.role,
    }


def check_cover(scene: Scene, contract: Cover) -> dict[str, Any]:
    from assembly.cover_enclosure import check_voids

    coverage = _coverage(scene, contract)
    contacts = [
        _contact(scene, contract, contact) for contact in contract.retention.contacts
    ]
    target_volume = crop(scene.body(contract.body).solid(), contract.region).volume()
    enclosure = check_voids(scene, contract)
    connected = len(scene.body(contract.cover).solid().decompose()) == 1
    ok = (
        bool(enclosure)
        and target_volume > VOLUME_EPS
        and connected
        and all(r["status"] == "pass" for r in coverage + contacts + enclosure)
    )
    names = {
        contract.cover,
        contract.body,
        *contract.source_sha256,
        *(opening.part for opening in contract.allowed_openings),
    }
    sources = [_provenance(scene, name) for name in sorted(names)]
    pins = _source_pins(sources, contract, scene)
    ok = ok and all(pin["status"] == "pass" for pin in pins)
    return {
        "name": contract.name,
        "status": "pass" if ok else "fail",
        "coverage": coverage,
        "enclosed_voids": enclosure,
        "connected_cover": connected,
        "source_pins": pins,
        "retention": {"mechanism": contract.retention.mechanism, "contacts": contacts},
        "target_body_volume_mm3": round(target_volume, 5),
        "physical_retention": "UNVERIFIED",
        "physical_fit": "UNVERIFIED",
        "limits": "geometry only; no insertion/pull-off force or printed fit has been tested",
        "coverage_method": "outward projection of directionally eroded walls to roof; occupied openings only",
        "contract_sha256": hashlib.sha256(
            json.dumps(asdict(contract), sort_keys=True).encode()
        ).hexdigest(),
        "sources": sources,
    }


def run_cover_checks(scene: Scene) -> list[dict[str, Any]]:
    if scene.spec.covers:
        _require_geometry()
    return [check_cover(scene, contract) for contract in scene.spec.covers]


def _require_geometry() -> None:
    required = ("minkowski_difference", "minkowski_sum", "ray_cast")
    if any(not hasattr(m3.Manifold, name) for name in required):
        raise MissingDependency(
            "manifold3d morphology/ray capabilities",
            install="uv pip install --upgrade 'manifold3d>=3.5.1'",
            degrades="functional cover checks cannot run",
            command="assembly",
        )


def _opening_allowances(
    scene: Scene,
    contract: Cover,
    face: str,
    band: m3.Manifold,
    expected: m3.CrossSection,
) -> tuple[m3.CrossSection, list[dict[str, Any]]]:
    exemptions = m3.CrossSection()
    opening_reports = []
    for opening in contract.allowed_openings:
        if opening.face != face:
            continue
        shadow = _opening_shadow(scene, opening, band) ^ expected
        exemptions = exemptions + shadow
        opening_reports.append(
            {
                "part": opening.part,
                "reason": opening.reason,
                "occupied_allowance_mm2": round(shadow.area(), 5),
                "status": "pass" if shadow.area() > AREA_EPS else "fail",
            }
        )
    return exemptions, opening_reports


def _outer_volume(
    contract: Cover, face: str, band: m3.Manifold, cover: m3.Manifold
) -> m3.Manifold:
    bounds = solid_box(band)
    lo, hi = list(bounds[:3]), list(bounds[3:])
    axis = face_axis(face)
    outer = solid_box(cover)
    if face[0] == "+":
        hi[axis] = max(hi[axis], outer[axis + 3])
    else:
        lo[axis] = min(lo[axis], outer[axis])
    return cover ^ box_solid(lo, hi)


def _thick_shadow(solid: m3.Manifold, axis: int, thickness: float) -> m3.CrossSection:
    # A thin 3D kernel approximates a normal line segment to 1e-5 mm tangentially.
    # Unlike intersecting two translated skins, erosion requires solid material
    # through the entire requested thickness, including separated parallel skins.
    size = [2e-5, 2e-5, 2e-5]
    size[axis] = thickness
    eroded = solid.minkowski_difference(m3.Manifold.cube(tuple(size), True))
    return _projection(eroded, axis).offset(1.1e-5)


def _entry_area(contract: Cover, band: m3.Manifold, axis: int) -> m3.CrossSection:
    if contract.entry_depth_mm <= 0:
        return m3.CrossSection()
    bounds = solid_box(band)
    lo, hi = list(bounds[:3]), list(bounds[3:])
    opening = face_axis(contract.opening_face)
    if contract.opening_face[0] == "+":
        lo[opening] = hi[opening] - contract.entry_depth_mm
    else:
        hi[opening] = lo[opening] + contract.entry_depth_mm
    return _projection(band ^ box_solid(lo, hi), axis)


def _missing_wall(
    contract: Cover, face: str, band: m3.Manifold, cover: m3.Manifold
) -> m3.CrossSection:
    axis = face_axis(face)
    expected = _projection(band, axis)
    outer = _outer_volume(contract, face, band, cover)
    entry = _entry_area(contract, band, axis)
    missing = expected - _projection(outer, axis)
    # The convex envelope itself tapers at sloped roof edges. Compare thickness
    # where the intended band has that thickness; still test closure everywhere.
    regular_expected = (
        _thick_shadow(band, axis, contract.min_wall_mm - LENGTH_EPS) - entry
    )
    regular = regular_expected - _thick_shadow(
        outer, axis, contract.min_wall_mm - LENGTH_EPS
    )
    if entry.area() <= AREA_EPS:
        return missing + regular
    entry_expected = (
        _thick_shadow(band, axis, contract.entry_min_wall_mm - LENGTH_EPS) ^ entry
    )
    return (
        missing
        + regular
        + (
            entry_expected
            - _thick_shadow(outer, axis, contract.entry_min_wall_mm - LENGTH_EPS)
        )
    )


def _source_pins(
    sources: list[dict[str, Any]], contract: Cover, scene: Scene
) -> list[dict[str, Any]]:
    pins = [
        {
            "part": source["part"],
            "expected_sha256": contract.source_sha256[source["part"]],
            "actual_sha256": source["source_sha256"],
            "status": "pass"
            if source["source_sha256"] == contract.source_sha256[source["part"]]
            else "fail",
        }
        for source in sources
        if source["part"] in contract.source_sha256
    ]
    references = {
        contract.body,
        *(opening.part for opening in contract.allowed_openings),
    }
    missing = [
        name
        for name in references
        if not scene.spec.parts[name].printable and name not in contract.source_sha256
    ]
    return pins + [
        {
            "part": name,
            "status": "fail",
            "reason": "external mating/port reference requires source_sha256 pin",
        }
        for name in sorted(missing)
    ]
