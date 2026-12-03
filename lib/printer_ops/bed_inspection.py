"""Conservative agreement over independently captured bed observations; no printer I/O.

A consensus is limited to validated visible plate regions, never proof of absolute absence.
No observation or native camera label authorizes motion, resume, cancel or reference capture.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

MIN_FRAMES = 3
MIN_VIEW = 0.85
MAX_FRAME_AGE_S = 5.0


@dataclass(frozen=True)
class Observation:
    sha256: str
    captured_at: float
    modified_at: float | None
    view_key: str
    z: float | None
    bed: str
    plate: str
    light_on: bool
    reference_valid: bool
    view_fraction: float | None
    problems: tuple[str, ...]


def _finite(value: object) -> bool:
    return (
        isinstance(value, (float, int))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def frame_problems(row: Observation) -> list[str]:
    reasons = list(row.problems)
    if not _finite(row.z):
        reasons.append("Z is unknown or non-finite")
    if not row.light_on:
        reasons.append("chamber light is not verified on")
    if not row.reference_valid:
        reasons.append("no valid matching reference")
    if (
        not _finite(row.view_fraction)
        or not MIN_VIEW <= float(row.view_fraction or 0) <= 1
    ):
        reasons.append("plate visibility is unknown or below 85%")
    if not (_finite(row.captured_at) and _finite(row.modified_at)):
        reasons.append("camera timestamp is unavailable")
    elif not -1 <= row.captured_at - float(row.modified_at or 0) <= MAX_FRAME_AGE_S:
        reasons.append("camera frame is stale or its clock is inconsistent")
    if row.plate != "present":
        reasons.append("build plate presence is unverified or missing")
    if row.bed not in ("clear", "occupied"):
        reasons.append("frame judgement is inconclusive")
    if len(row.sha256) != 64 or any(c not in "0123456789abcdef" for c in row.sha256):
        reasons.append("image identity is missing or malformed")
    return reasons


def _trusted_rows(
    rows: Sequence[Observation], duplicates: set[str]
) -> tuple[list[Observation], list[str]]:
    reasons: list[str] = []
    trusted: list[Observation] = []
    for row in rows:
        problems = frame_problems(row)
        if row.sha256 in duplicates:
            problems.append(
                "repeated frame: independent observations are not established"
            )
        reasons.extend(problems)
        if not problems:
            trusted.append(row)
    return trusted, reasons


def _view_result(rows: Sequence[Observation], duplicates: set[str]) -> dict[str, Any]:
    trusted, reasons = _trusted_rows(rows, duplicates)
    zs = [float(row.z) for row in trusted if row.z is not None]
    if zs and max(zs) - min(zs) > 0.15:
        reasons.append("different Z positions were labelled as the same view")
        trusted = []
    votes = Counter(row.bed for row in trusted)
    verdict = "unknown"
    if votes["occupied"] >= 2:
        verdict = "occupied"
    elif (
        len(rows) >= MIN_FRAMES
        and len(trusted) == len(rows)
        and votes["clear"] == len(rows)
    ):
        verdict = "clear"
    if len(rows) < MIN_FRAMES:
        reasons.append("fewer than three observations at this view")
    if votes["clear"] and votes["occupied"]:
        reasons.append("frames disagree; not an empty-bed confirmation")
    return {
        "bed": verdict,
        "frames": len(rows),
        "trusted_frames": len(trusted),
        "votes": dict(votes),
        "reasons": sorted(set(reasons)),
    }


def _overall_state(views: dict[str, Any]) -> str:
    states = [view["bed"] for view in views.values()]
    bed = "occupied" if "occupied" in states else "unknown"
    if states and all(state == "clear" for state in states):
        bed = "clear"
    return bed


def summarize(
    rows: Sequence[Observation], *, expected_views: Sequence[str] | None = None
) -> dict[str, Any]:
    hashes = Counter(row.sha256 for row in rows)
    duplicates = {key for key, count in hashes.items() if count > 1}
    keys = list(
        dict.fromkeys([*(expected_views or []), *(row.view_key for row in rows)])
    )
    views = {
        key: _view_result([row for row in rows if row.view_key == key], duplicates)
        for key in keys
    }
    bed = _overall_state(views)
    return {
        "bed": bed,
        "views": views,
        "automatic_action": "none",
        "reconstruction": "not_performed",
        "scope": "validated visible plate regions only",
        "physical_absence_proven": False,
    }


def native_alarm_note(label: str, area: float) -> str:
    if label == "item" and math.isfinite(area) and area >= 0.90:
        return (
            "Near-full-frame detection: physical obstacle unverified; inspect fresh lit frames. "
            "Keep the native pause; this may be a real large object or a camera/classifier error."
        )
    return ""
