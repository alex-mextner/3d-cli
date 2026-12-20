from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from printer_ops import bed_inspection as inspection


def frame(n: int, **changes: Any) -> inspection.Observation:
    item = inspection.Observation(
        sha256=f"{n:064x}",
        captured_at=100.0 + n,
        modified_at=100.0 + n,
        view_key="10",
        z=10.0,
        bed="clear",
        plate="present",
        light_on=True,
        reference_valid=True,
        view_fraction=0.98,
        problems=(),
    )
    return replace(item, **changes)


def test_three_unique_trusted_clear_frames_are_required() -> None:
    assert inspection.summarize([frame(1), frame(2)])["bed"] == "unknown"
    result = inspection.summarize([frame(i) for i in (1, 2, 3)])
    assert result["bed"] == "clear"
    assert result["automatic_action"] == "none"
    assert result["reconstruction"] == "not_performed"


@pytest.mark.parametrize(
    "changes",
    [
        {"modified_at": 0.0},
        {"modified_at": None},
        {"light_on": False},
        {"reference_valid": False},
        {"view_fraction": 0.2},
        {"view_fraction": None},
        {"z": None},
        {"z": float("nan")},
        {"problems": ("Z is not homed",)},
        {"bed": "unknown"},
        {"plate": "unknown"},
        {"captured_at": float("inf")},
    ],
)
def test_untrustworthy_frame_cannot_vote_clear(changes: dict[str, Any]) -> None:
    assert (
        inspection.summarize([frame(1), frame(2), frame(3, **changes)])["bed"]
        == "unknown"
    )


def test_repeated_or_conflicting_frames_do_not_certify_empty() -> None:
    assert inspection.summarize([frame(1), frame(1), frame(1)])["bed"] == "unknown"
    assert (
        inspection.summarize([frame(1), frame(2), frame(3, bed="occupied")])["bed"]
        == "unknown"
    )


def test_consistent_obstacle_preserved_and_bad_frame_cannot_hide_it() -> None:
    result = inspection.summarize(
        [frame(1, bed="occupied"), frame(2, bed="occupied"), frame(3, light_on=False)]
    )
    assert result["bed"] == "occupied"
    assert result["automatic_action"] == "none"


def test_each_view_needs_its_own_agreement_and_missing_views_fail_closed() -> None:
    rows = [frame(i) for i in (1, 2, 3)] + [frame(4, view_key="40", z=40)]
    assert inspection.summarize(rows, expected_views=["10", "40"])["bed"] == "unknown"
    assert (
        inspection.summarize(rows[:3], expected_views=["10", "40"])["bed"] == "unknown"
    )
    rows += [frame(i, view_key="40", z=40) for i in (5, 6)]
    assert inspection.summarize(rows, expected_views=["10", "40"])["bed"] == "clear"


def test_near_full_frame_alarm_is_unverified_not_a_clearance() -> None:
    note = inspection.native_alarm_note("item", 0.9954)
    assert "unverified" in note.lower()
    assert "inspect" in note.lower()
    assert inspection.native_alarm_note("noodle", 0.9954) == ""
    assert inspection.native_alarm_note("item", 0.1) == ""


def test_frames_from_different_z_cannot_be_merged_as_one_view() -> None:
    rows = [frame(1), frame(2, z=20.0), frame(3)]
    assert inspection.summarize(rows)["bed"] == "unknown"
