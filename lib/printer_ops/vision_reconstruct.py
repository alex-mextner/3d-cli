"""Calibrated sparse triangulation with observability gates; no guessed monocular depth.

Projection matrices must share a metric object coordinate system. Accepted sparse points
are evidence about matched surfaces only: unseen space remains unknown, never empty.
"""

from __future__ import annotations
import math
from collections.abc import Sequence
from typing import Any


def _calibrated_inputs(
    projections: Sequence[Any], observations: Sequence[Any]
) -> tuple[list[Any], Any]:
    import numpy as np

    if len(projections) < 2 or len(projections) != len(observations):
        raise ValueError("at least two aligned calibrated observations required")
    ps = [np.asarray(p, dtype=float) for p in projections]
    xy = np.asarray(observations, dtype=float)
    if xy.shape != (len(ps), 2) or not np.isfinite(xy).all():
        raise ValueError("finite image points required")
    for p in ps:
        if (
            p.shape != (3, 4)
            or not np.isfinite(p).all()
            or np.linalg.matrix_rank(p) != 3
        ):
            raise ValueError("finite rank-three 3x4 calibrated projection required")
    return ps, xy


def triangulate(
    projections: Sequence[Any],
    observations: Sequence[Any],
    *,
    min_parallax_deg: float = 1.0,
    max_reprojection_px: float = 2.0,
) -> dict[str, Any]:
    import numpy as np

    if not (
        math.isfinite(min_parallax_deg)
        and 0 < min_parallax_deg < 90
        and math.isfinite(max_reprojection_px)
        and max_reprojection_px > 0
    ):
        raise ValueError("finite positive observability limits required")
    ps, xy = _calibrated_inputs(projections, observations)
    rows = []
    centers = []
    for p, (x, y) in zip(ps, xy, strict=True):
        rows.extend([x * p[2] - p[0], y * p[2] - p[1]])
        _, _, vt = np.linalg.svd(p)
        if abs(vt[-1, 3]) < 1e-12:
            raise ValueError("finite perspective camera center required")
        centers.append(vt[-1, :3] / vt[-1, 3])
    _, _, vt = np.linalg.svd(np.asarray(rows))
    result: dict[str, Any] = {
        "accepted": False,
        "xyz": None,
        "physical_absence_proven": False,
    }
    if abs(vt[-1, 3]) < 1e-12:
        return {**result, "reason": "degenerate depth / no triangulation parallax"}
    point = vt[-1, :3] / vt[-1, 3]
    rays = np.asarray([point - c for c in centers])
    norms = np.linalg.norm(rays, axis=1)
    if (norms < 1e-9).any():
        return {**result, "reason": "point coincides with camera center"}
    rays = rays / norms[:, None]
    cosine = np.clip(rays @ rays.T, -1, 1)
    parallax = float(np.degrees(np.arccos(cosine)).max())
    result["parallax_deg"] = parallax
    if parallax < min_parallax_deg:
        return {**result, "reason": "insufficient parallax: depth is unobservable"}
    predicted = np.array([p @ np.r_[point, 1.0] for p in ps])
    if (predicted[:, 2] <= 0).any():
        return {**result, "reason": "point is behind a camera"}
    errors = predicted[:, :2] / predicted[:, 2, None] - xy
    rms = float(np.sqrt(np.mean(np.sum(errors * errors, axis=1))))
    result["reprojection_rms_px"] = rms
    if rms > max_reprojection_px:
        return {
            **result,
            "reason": "inconsistent correspondence / excessive reprojection error",
        }
    return {
        **result,
        "accepted": True,
        "xyz": point.tolist(),
        "reason": "calibrated sparse point only",
    }
