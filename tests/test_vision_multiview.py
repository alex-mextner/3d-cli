"""Metric multiview contracts, with synthetic camera observations and no printer I/O."""

from __future__ import annotations
import importlib
import numpy as np
import pytest
from vision_geometry import CameraModel


def module():
    return importlib.import_module("printer_ops.vision_multiview")


def camera():
    return CameraModel(
        640,
        480,
        500,
        500,
        320,
        240,
        (0, 0, 0, 0, 0),
        (0, 0, 0),
        (-110, -110, 350),
        bed=(0, 0, 220, 220),
    )


def test_calibrated_three_views_recover_metric_surface_not_empty_space():
    cam = camera()
    zs = [10, 40, 80]
    points = np.array([[25, 40, 0], [60, 60, 12], [170, 170, 28]], float)
    tracks = np.stack([cam.project(points, z) for z in zs], axis=1)
    result = module().reconstruct(cam, zs, tracks)
    assert result["accepted_points"] == 3
    assert np.allclose(result["points_mm"], points, atol=1e-5)
    assert result["physical_absence_proven"] is False and result["bed"] == "unknown"


def test_identical_camera_positions_cannot_fabricate_depth():
    cam = camera()
    zs = [10, 10, 10]
    p = np.array([[30, 40, 20.0]])
    r = module().reconstruct(cam, zs, np.stack([cam.project(p, z) for z in zs], axis=1))
    assert r["accepted_points"] == 0 and r["rejected_points"] == 1


def test_inconsistent_correspondence_and_outside_volume_are_rejected():
    cam = camera()
    zs = [10, 40, 80]
    p = np.array([[30, 40, 20.0], [400, 400, 20.0]])
    tracks = np.stack([cam.project(p, z) for z in zs], axis=1)
    tracks[0, 1] += 30
    r = module().reconstruct(cam, zs, tracks)
    assert r["accepted_points"] == 0 and r["rejected_points"] == 2


def test_two_observations_are_not_enough_for_persistent_multiview_confirmation():
    cam = camera()
    zs = [10, 40]
    p = np.array([[30, 40, 20.0]])
    with pytest.raises(ValueError, match="three"):
        module().reconstruct(cam, zs, np.stack([cam.project(p, z) for z in zs], axis=1))


def test_fisheye_distortion_is_undone_before_metric_triangulation():
    from dataclasses import replace

    cam = replace(camera(), model="fisheye", dist=(0.03, -0.01, 0, 0))
    zs = [10, 40, 80]
    p = np.array([[30, 40, 20.0], [180, 160, 30.0]])
    r = module().reconstruct(cam, zs, np.stack([cam.project(p, z) for z in zs], axis=1))
    assert np.allclose(r["points_mm"], p, atol=0.01)


def test_matching_real_pixel_warps_and_duplicate_rejection():
    import cv2

    rng = np.random.default_rng(10)
    image = rng.integers(40, 210, (480, 640), dtype=np.uint8)
    blurred = cv2.GaussianBlur(image, (3, 3), 0.5)
    images = [
        cv2.cvtColor(
            cv2.warpAffine(
                blurred,
                np.asarray([[1, 0, x], [0, 1, 0]], dtype=np.float32),
                (640, 480),
            ),
            cv2.COLOR_GRAY2BGR,
        )
        for x in (0, 10, 20)
    ]
    tracks = module().match_views(images)
    assert len(tracks) > 20
    assert np.median(np.abs(tracks[:, 2, 0] - tracks[:, 0, 0] - 20)) < 1
    with pytest.raises(ValueError, match="repeat"):
        module().match_views([images[0], images[0], images[2]])


def test_no_calibration_reports_only_registration_and_never_writes_fake_cloud(tmp_path):
    r = module().describe_uncalibrated(np.array([[[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]]]))
    assert r["reconstruction"] == "unavailable_uncalibrated"
    assert r["bed"] == "unknown" and not r["physical_absence_proven"]


def test_stationary_chamber_features_are_not_reported_as_moving_bed_evidence():
    tracks = np.array(
        [
            [[1.0, 2.0], [1.0, 2.0], [1.0, 2.0]],
            [[10.0, 20.0], [15.0, 25.0], [20.0, 30.0]],
        ]
    )
    result = module().describe_uncalibrated(tracks)
    assert result["stationary_tracks"] == 1 and result["moving_tracks"] == 1
    assert result["bed"] == "unknown"
