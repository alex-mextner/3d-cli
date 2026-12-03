"""Small exact shrouds: a convex roof, four walls, supported interior ribs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from assembly_fixtures import box, write_stl
from manifold3d import Manifold


def cover_fixture(tmp: Path, defect: str = "") -> dict[str, Any]:
    body = box((-10, -8, -2), (10, 8, 12))
    cover = box((-11.44, -9.44, -6), (11.44, 9.44, 12)) - box(
        (-10.04, -8.04, -4), (10.04, 8.04, 13)
    )
    contacts = []
    for x in (-3.0, 1.0):
        for sign in (-1, 1):
            y0, y1 = sorted((sign * 7.88, sign * 8.2))
            cover += box((x, y0, -1), (x + 2, y1, 0))
            contacts.append(
                {
                    "name": f"rib-{x}-{sign}",
                    "face": "-Y" if sign < 0 else "+Y",
                    "zone": {"min": [x, y0, -1], "max": [x + 2, y1, 0]},
                }
            )
    cover = _defect(cover, defect)
    write_stl(tmp / "body.stl", body)
    write_stl(tmp / "cover.stl", cover)
    return {
        "name": "supported-shroud",
        "parts": {"body": {"mesh": "body.stl"}, "cover": {"mesh": "cover.stl"}},
        "mates": [
            {
                "name": "rib-fit",
                "a": "body",
                "b": "cover",
                "kind": "press",
                "interference_mm": 0.12,
                "tol_mm": 0.01,
            }
        ],
        "covers": [
            {
                "name": "shroud",
                "cover": "cover",
                "body": "body",
                "region": {"min": [-10, -8, 0], "max": [10, 8, 12]},
                "opening_face": "+Z",
                "nominal_clearance_mm": 0.04,
                "fit_tolerance_mm": 0.04,
                "min_wall_mm": 1.2,
                "void_seeds": [[0, 0, -3]],
                "retention": {
                    "mechanism": "friction_ribs",
                    "min_interference_mm": 0.08,
                    "max_interference_mm": 0.18,
                    "min_contact_area_mm2": 1.0,
                    "min_backing_mm": 1.2,
                    "max_roof_distance_mm": 4.0,
                    "contacts": contacts,
                },
            }
        ],
    }


def _defect(cover: Manifold, defect: str) -> Manifold:
    cuts = {
        "short": ((-20, -20, 4), (20, 20, 20)),
        "missing-side": ((-12, -7.9, -3.9), (-10, 7.9, 13)),
        "roof-window": ((-8, -10, -3.8), (8, -8, -2.5)),
        "thin-backing": ((-3.1, -9.5, -3.9), (-0.9, -8.85, 0.1)),
        "floating-ribs": ((-4, -8.01, -1.1), (4, 8.01, 0.1)),
    }
    return cover - box(*cuts[defect]) if defect in cuts else cover
