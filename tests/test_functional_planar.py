"""The planar view of a prismatic part: cross-section, prismatic check, mesh, seat gap, mouth width."""

from __future__ import annotations

import math

import numpy as np
import pytest
import trimesh
from shapely.geometry import Point

from functional import planar
from functional.model import Unsupported
from functional_fixtures import (
    STRONG,
    WEAK,
    clip_mesh,
    clip_polygon,
    flat_cradle_mesh,
    extrude,
)

AXIS_Z = (0.0, 0.0, 1.0)
LARGE_CENTRE = (WEAK.x_large, WEAK.y_large)
SMALL_CENTRE = (WEAK.x_small, WEAK.y_small)


def section_of(
    mesh: trimesh.Trimesh, centre: tuple[float, float], radius: float
) -> planar.Section:
    return planar.part_section(mesh, centre, radius)


def test_the_mid_plane_section_reproduces_the_profile_and_the_width() -> None:
    sec = section_of(clip_mesh(), LARGE_CENTRE, 4.5)
    assert sec.polygon.area == pytest.approx(clip_polygon().area, rel=1e-4)
    assert sec.width_mm == pytest.approx(10.0)
    assert sec.dropped_islands == 0 and sec.prismatic_error < 1e-6


def test_a_slot_outside_the_mate_window_does_not_break_the_prismatic_check() -> None:
    """The real STL has a vertical screw slot through the back plate: the mid-plane cuts the plate in two."""
    sec = section_of(clip_mesh(slot=True), LARGE_CENTRE, 4.5)
    assert sec.dropped_islands == 1 and 2.0 < sec.dropped_area_mm2 < 12.0
    slot_gap = (
        WEAK.slot_length * WEAK.back_thickness
    )  # the stadium slot cut across the 2.4 mm plate at mid-height
    assert sec.polygon.geom_type == "Polygon"
    assert sec.polygon.area + sec.dropped_area_mm2 + slot_gap == pytest.approx(
        clip_polygon().area, rel=2e-3
    )


def test_a_feature_that_changes_along_the_axis_inside_the_window_is_not_prismatic() -> (
    None
):
    mesh = clip_mesh()
    notch = trimesh.creation.box((3.0, 3.0, 3.0))
    notch.apply_translation(
        [WEAK.x_large, WEAK.y_large + WEAK.bore_large / 2 + WEAK.wall / 2, 5.0]
    )  # mid-wall, upper arm
    cut = trimesh.boolean.difference(
        [mesh, notch], engine="manifold"
    )  # a pocket in one arm, mid-height only
    with pytest.raises(Unsupported) as exc:
        section_of(cut, LARGE_CENTRE, 4.5)
    assert exc.value.code == "NOT_PRISMATIC" and "axis" in exc.value.text


def test_a_part_with_no_material_near_the_counterpart_has_an_empty_window_section() -> (
    None
):
    sec = section_of(clip_mesh(), (60.0, 60.0), 4.5)
    assert sec.polygon.is_empty


def test_the_axis_frame_turns_any_axis_into_local_z() -> None:
    frame = planar.axis_frame((1.0, 0.0, 0.0))
    assert np.allclose(frame.vector((1.0, 0.0, 0.0)), (0.0, 0.0, 1.0), atol=1e-12)
    ident = planar.axis_frame(AXIS_Z)
    assert np.allclose(ident.vector((0.3, 0.4, 0.5)), (0.3, 0.4, 0.5))
    flipped = planar.axis_frame((0.0, 0.0, -1.0))
    assert np.allclose(flipped.vector((0.0, 0.0, -1.0)), (0.0, 0.0, 1.0), atol=1e-12)
    # a part lying along X is analysed after the same rotation: same area, same width
    rot = trimesh.transformations.rotation_matrix(math.pi / 2, [0, 1, 0])  # Z -> X
    along_x = clip_mesh().copy()
    along_x.apply_transform(rot)
    local_frame = planar.axis_frame((1.0, 0.0, 0.0))
    local_centre = local_frame.point(rot[:3, :3] @ [*LARGE_CENTRE, 5.0])
    sec = section_of(local_frame.mesh(along_x), (local_centre[0], local_centre[1]), 4.5)
    assert sec.polygon.area == pytest.approx(clip_polygon().area, rel=1e-3)
    assert sec.width_mm == pytest.approx(10.0)


def test_the_mesh_is_a_polygon_triangulation_within_one_percent_of_its_area() -> None:
    poly = section_of(clip_mesh(), LARGE_CENTRE, 4.5).polygon
    mesh = planar.triangulate(poly, h=0.4)
    assert abs(mesh.area - poly.area) / poly.area < 0.01
    assert len(mesh.points) > 800 and mesh.triangles.max() < len(mesh.points)
    assert set(np.unique(mesh.triangles)) == set(
        range(len(mesh.points))
    )  # no orphan node
    assert mesh.min_angle_deg > 8.0
    finer = planar.triangulate(poly, h=0.25)
    assert len(finer.points) > len(mesh.points)


def test_a_mesh_that_misses_the_polygon_area_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    poly = section_of(clip_mesh(), LARGE_CENTRE, 4.5).polygon
    monkeypatch.setattr(planar, "AREA_TOLERANCE", 1e-9)
    with pytest.raises(Unsupported) as exc:
        planar.triangulate(poly, h=0.4)
    assert exc.value.code == "MESH_QUALITY"


@pytest.mark.parametrize(
    "dims, centre, diameter, expected",
    [
        (
            WEAK,
            LARGE_CENTRE,
            9.0,
            -0.05,
        ),  # tube 9.0 in a bore of 8.9: 0.05 mm radial interference
        (WEAK, SMALL_CENTRE, 6.0, -0.05),
    ],
)
def test_the_seat_gap_is_measured_from_the_mesh_with_interference_negative(
    dims, centre, diameter, expected
) -> None:
    poly = section_of(clip_mesh(dims), centre, diameter / 2).polygon
    assert planar.seat_gap(poly, centre, diameter / 2) == pytest.approx(
        expected, abs=2e-3
    )
    assert planar.seat_gap(poly, centre, diameter / 2 - 0.2) == pytest.approx(
        expected + 0.2, abs=2e-3
    )


def test_a_counterpart_centre_inside_the_material_is_reported() -> None:
    poly = section_of(clip_mesh(), LARGE_CENTRE, 4.5).polygon
    inside = (WEAK.back_thickness / 2, WEAK.y_large)
    assert (
        planar.seat_gap(poly, inside, 4.5) < -4.0
    )  # deep inside: the distance is signed, never a clearance


@pytest.mark.parametrize(
    "dims, centre, expected",
    [
        (WEAK, LARGE_CENTRE, 8.747),
        (
            WEAK,
            SMALL_CENTRE,
            2 * (WEAK.y_large - WEAK.bore_large / 2 - WEAK.wall - WEAK.y_small),
        ),
        (STRONG, LARGE_CENTRE, 8.601),
    ],
)
def test_the_mouth_width_is_the_free_passage_measured_along_the_extraction_path(
    dims, centre, expected
) -> None:
    poly = section_of(clip_mesh(dims), centre, 3.0).polygon
    assert planar.free_passage_width(poly, centre, (1.0, 0.0)) == pytest.approx(
        expected, abs=0.01
    )


def test_a_cradle_that_does_not_wrap_the_tube_has_a_mouth_wider_than_the_tube() -> None:
    centre = (7.65, 6.0)
    poly = section_of(flat_cradle_mesh(), centre, 4.5).polygon
    assert planar.free_passage_width(poly, centre, (1.0, 0.0)) > 9.0


def test_a_counterpart_mesh_is_a_circle_measured_from_its_own_section() -> None:
    tube = trimesh.creation.cylinder(radius=4.5, height=14.0, sections=96)
    tube.apply_translation([7.65, 12.65, 5.0])
    centre, radius, err = planar.counterpart_circle(tube, hint=(7.65, 12.65))
    assert (
        centre == pytest.approx((7.65, 12.65), abs=1e-3)
        and radius == pytest.approx(4.5, abs=5e-3)
        and err < 5e-3
    )
    square = trimesh.creation.box((8.0, 8.0, 10.0))
    with pytest.raises(Unsupported) as exc:
        planar.counterpart_circle(square, hint=(0.0, 0.0))
    assert exc.value.code == "NOT_CIRCULAR"
