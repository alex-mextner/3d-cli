"""Offline feature matching and calibrated sparse reconstruction of inspection images.

The result describes observed surfaces, never unseen free space or permission to resume.
Models/NumPy/OpenCV are lazy imports so CLI discovery remains lightweight.
"""

from __future__ import annotations
from collections import Counter
import hashlib
import math
from typing import Any


def _images(images: list[Any]) -> list[Any]:
    import cv2
    import numpy as np

    if len(images) < 3 or len(images) > 8:
        raise ValueError("three to eight views required")
    shape = images[0].shape
    if any(im.shape != shape or im.dtype != np.uint8 for im in images):
        raise ValueError("identical image dimensions and uint8 pixels required")
    hashes = [hashlib.sha256(im.tobytes()).digest() for im in images]
    if len(set(hashes)) != len(hashes):
        raise ValueError("repeated image cannot establish independent views")
    gray = [cv2.cvtColor(im, cv2.COLOR_BGR2GRAY) for im in images]
    if any(float(im.mean()) < 15 or float(im.std()) < 3 for im in gray):
        raise ValueError("dark or textureless image: geometry unobservable")
    return gray


def _correspondences(matcher: Any, first: Any, other: Any) -> dict[int, int]:
    if first is None or other is None or len(other) < 2:
        return {}
    pairs = matcher.knnMatch(first, other, k=2)
    reverse = {m.queryIdx: m.trainIdx for m in matcher.match(other, first)}
    return {
        a.queryIdx: a.trainIdx
        for a, b in pairs
        if a.distance < 0.70 * b.distance and reverse.get(a.trainIdx) == a.queryIdx
    }


def match_views(images: list[Any]) -> Any:
    """NxVx2 pixel tracks present in ALL views; mutual SIFT/ratio correspondences."""
    import cv2
    import numpy as np

    gray = _images(images)
    detector = cv2.SIFT.create(nfeatures=1500)
    features = [detector.detectAndCompute(im, None) for im in gray]
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    mappings = [_correspondences(matcher, features[0][1], d) for _, d in features[1:]]
    common = set.intersection(*(set(m) for m in mappings))
    tracks = [
        [
            features[0][0][idx].pt,
            *[features[j + 1][0][m[idx]].pt for j, m in enumerate(mappings)],
        ]
        for idx in sorted(common)
    ]
    return np.asarray(tracks, dtype=float).reshape(-1, len(images), 2)


def describe_uncalibrated(tracks: Any) -> dict[str, Any]:
    """Registration diagnostics without a guessed focal length or invented metric depth."""
    import cv2
    import numpy as np

    displacement = np.linalg.norm(tracks - tracks[:, :1], axis=2).max(axis=1)
    stationary = int((displacement <= 2.0).sum())
    views = []
    for j in range(1, tracks.shape[1]):
        h, mask = (
            (None, None)
            if len(tracks) < 8
            else cv2.findHomography(tracks[:, 0], tracks[:, j], cv2.RANSAC, 2.0)
        )
        views.append(
            {
                "view": j,
                "homography_available": h is not None,
                "planar_inliers": int(mask.sum()) if mask is not None else 0,
                "matched_tracks": len(tracks),
            }
        )
    return {
        "reconstruction": "unavailable_uncalibrated",
        "matched_tracks": len(tracks),
        "stationary_tracks": stationary,
        "moving_tracks": len(tracks) - stationary,
        "background_warning": "Stationary chamber/head features are not moving-bed evidence.",
        "registrations": views,
        "bed": "unknown",
        "physical_absence_proven": False,
        "reason": "Metric calibration required; planar matches cannot certify an empty bed.",
    }


def _projections(camera: Any, heights: list[float]) -> tuple[Any, list[Any]]:
    import cv2
    import numpy as np

    k = np.array([[camera.fx, 0, camera.cx], [0, camera.fy, camera.cy], [0, 0, 1.0]])
    r = cv2.Rodrigues(np.asarray(camera.rvec, dtype=float))[0]
    t = np.asarray(camera.tvec, dtype=float)
    ps = [
        k @ np.column_stack((r, t - r[:, 2] * z if camera.bed_moves_z else t))
        for z in heights
    ]
    return k, ps


def _undistort(camera: Any, k: Any, tracks: Any) -> Any:
    import cv2
    import numpy as np

    if not len(tracks):
        return tracks.copy()
    points = tracks.reshape(-1, 1, 2)
    dist = np.asarray(camera.dist, dtype=float)
    if camera.model == "fisheye":
        out = cv2.fisheye.undistortPoints(points, k, dist, P=k)
    else:
        out = cv2.undistortPoints(points, k, dist, P=k)
    return out.reshape(tracks.shape)


def _in_volume(camera: Any, xyz: list[float]) -> bool:
    x0, y0, x1, y1 = camera.bed
    x, y, z = xyz
    return x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1 and -1 <= z <= 200


def reconstruct(camera: Any, heights: list[float], tracks: Any) -> dict[str, Any]:
    """Metric sparse surfaces with >=3 views, distortion correction and reprojection gates."""
    import numpy as np
    from printer_ops.vision_reconstruct import triangulate

    if len(heights) < 3:
        raise ValueError("at least three views required")
    tracks = np.asarray(tracks, dtype=float)
    if (
        tracks.ndim != 3
        or tracks.shape[1:] != (len(heights), 2)
        or not np.isfinite(tracks).all()
    ):
        raise ValueError("finite NxVx2 observations required")
    if any(not math.isfinite(z) for z in heights):
        raise ValueError("finite camera heights required")
    k, ps = _projections(camera, heights)
    corrected = _undistort(camera, k, tracks)
    points = []
    quality = []
    rejects: Counter[str] = Counter()
    for row in corrected:
        result = triangulate(ps, row)
        if not result["accepted"]:
            rejects[result["reason"]] += 1
        elif not _in_volume(camera, result["xyz"]):
            rejects["outside bounded bed volume"] += 1
        else:
            points.append(result["xyz"])
            quality.append(
                {
                    "parallax_deg": result["parallax_deg"],
                    "reprojection_rms_px": result["reprojection_rms_px"],
                }
            )
    return {
        "reconstruction": "calibrated_sparse"
        if points
        else "insufficient_observations",
        "points_mm": points,
        "point_quality": quality,
        "accepted_points": len(points),
        "rejected_points": len(tracks) - len(points),
        "rejection_reasons": dict(rejects),
        "bed": "unknown",
        "physical_absence_proven": False,
        "scope": "Matched surfaces only; supplied calibration is not independently validated here.",
    }
