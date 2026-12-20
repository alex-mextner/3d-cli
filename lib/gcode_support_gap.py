"""Conservative support-contact gap selection; no printer access or threshold overrides.

Only same-object SUPPORT geometry can be carried across a declared removable gap.
The caller supplies its actual sliced layer thickness, not distance since that object
last extruded. Settings/gaps outside this bounded 0.4 mm policy stay unverified.
"""
from __future__ import annotations
import math
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence


def positive_mm(value: str | None) -> float | None:
    try:
        number = float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and 0 < number <= 0.4 else None


def declared_gap(config: Mapping[str, str]) -> float:
    if config.get("enable_support", "").lower() not in ("1", "true"):
        return 0.0
    return positive_mm(config.get("support_top_z_distance")) or 0.0


def support_levels(z: float, height: float | None, gap: float, levels: Sequence[float]) -> Sequence[float]:
    """Top-of-support Zs within one declared/rounded detach gap below bead bottom."""
    if height is None or not (0 < height <= 0.4 and 0 < gap <= 0.4):
        return ()
    rounded = math.ceil((gap - 1e-9) / height) * height
    if rounded > 0.4 + 1e-6:
        return ()
    bottom = z - height
    return levels[bisect_left(levels, bottom - rounded - 0.0011):bisect_right(levels, bottom + 0.0011)]
