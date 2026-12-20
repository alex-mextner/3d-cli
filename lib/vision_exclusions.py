"""Projection of intentional skips; active silhouettes always win overlaps."""

from __future__ import annotations
from typing import Any
from printer_ops.object_selection import ObjectSelection


def ignored_mask(
    selection: ObjectSelection, cam: Any, z: float, shape: tuple[int, int]
) -> Any:
    import numpy as np
    import vision_geometry as vg

    if not selection.excluded_names:
        return np.zeros(shape, dtype=np.uint8)
    if cam is None:
        raise ValueError(
            "excluded objects need a calibrated camera; presence is unknown"
        )
    ignored = vg.silhouette_mask(
        cam, z, shape, list(selection.excluded_polygons), pad_mm=3
    )
    if selection.active_polygons:
        active = vg.silhouette_mask(
            cam, z, shape, list(selection.active_polygons), pad_mm=3
        )
        ignored = ignored & ~active
    return ignored


def trim_presence(
    changed: Any, footprint: Any, region: Any, ignored: Any
) -> tuple[Any, Any, Any]:
    """Remove only a skipped object's projection. Do not crop away outside debris."""
    keep = ignored == 0
    return (
        changed & keep,
        None if footprint is None else footprint & keep,
        region & keep,
    )
