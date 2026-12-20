from __future__ import annotations
import numpy as np
import pytest
from printer_ops import vision_reconstruct as r


def cameras(baseline=50.0):
    k = np.array([[600.0, 0, 320.0], [0, 600.0, 180.0], [0, 0, 1.0]])
    return [
        k @ np.column_stack((np.eye(3), np.array([shift, 0, 0])))
        for shift in (0.0, -baseline)
    ]


def pixels(ps, point):
    h = np.r_[point, 1.0]
    return [tuple((p @ h)[:2] / (p @ h)[2]) for p in ps]


def test_triangulation_recovers_metric_point():
    ps = cameras()
    p = [10.0, 25.0, 350.0]
    answer = r.triangulate(ps, pixels(ps, p))
    assert answer["accepted"] and np.allclose(answer["xyz"], p, atol=0.001)
    assert answer["reprojection_rms_px"] < 1e-6
    assert answer["physical_absence_proven"] is False


def test_same_view_cannot_manufacture_3d():
    ps = cameras(0.0)
    assert not r.triangulate(ps, pixels(ps, [10.0, 25.0, 350.0]))["accepted"]


def test_tiny_baseline_is_rejected_as_unobservable_depth():
    ps = cameras(0.001)
    answer = r.triangulate(ps, pixels(ps, [10.0, 25.0, 350.0]))
    assert not answer["accepted"] and "parallax" in answer["reason"]


def test_bad_correspondence_reprojection_refuses_point():
    ps = cameras()
    xy = pixels(ps, [10.0, 25.0, 350.0])
    xy[1] = (xy[1][0], xy[1][1] + 25)
    assert not r.triangulate(ps, xy)["accepted"]


def test_points_behind_camera_are_rejected():
    ps = cameras()
    assert not r.triangulate(ps, pixels(ps, [10.0, 25.0, -350.0]))["accepted"]


def test_camera_matrices_must_be_calibrated_finite_rank_three():
    with pytest.raises(ValueError):
        r.triangulate([np.zeros((3, 4))] * 2, [(1, 2), (1, 2)])


def test_small_image_noise_has_bounded_error():
    ps = cameras()
    xy = np.array(pixels(ps, [10.0, 25.0, 350.0]))
    xy[1] += [0.2, 0.1]
    result = r.triangulate(ps, xy.tolist())
    assert (
        result["accepted"]
        and np.linalg.norm(np.array(result["xyz"]) - [10.0, 25.0, 350.0]) < 2
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_parallax_deg": float("nan")},
        {"max_reprojection_px": float("inf")},
        {"min_parallax_deg": -1},
        {"max_reprojection_px": 0},
    ],
)
def test_invalid_observability_limits_are_refused(kwargs):
    from printer_ops.vision_reconstruct import triangulate

    p = np.array([[100.0, 0, 0, 0], [0, 100, 0, 0], [0, 0, 1, 10]])
    with pytest.raises(ValueError, match="limits"):
        triangulate([p, p], [[1, 2], [1, 2]], **kwargs)
