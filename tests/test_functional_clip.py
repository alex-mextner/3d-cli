"""The `c_clip` backend end to end on procedural clips: the weak design that failed in practice, a stronger one, and the
cases the linter must refuse to wave through. FAST settings keep each sweep in seconds; the default is the converged one."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import trimesh

from functional import contract as fc
from functional import verify
from functional.model import MateResult, Settings
from functional_fixtures import (
    STRONG,
    WEAK,
    ClipDims,
    clip_mesh,
    contract_doc,
    flat_cradle_mesh,
    write_project,
)

FAST = Settings(element_size_mm=0.5, step_mm=0.05)
REQUIRED_N = 5.0 * 2.0  # the owner's SPEC.md: 5 N outward load, safety factor 2


def run_mates(
    tmp_path: Path,
    *,
    dims: ClipDims = WEAK,
    mesh: trimesh.Trimesh | None = None,
    doc: dict[str, Any] | None = None,
    mate: str = "large_tube",
    settings: Settings = FAST,
) -> MateResult:
    root = write_project(
        tmp_path / "p",
        doc if doc is not None else contract_doc(dims=dims),
        mesh=mesh if mesh is not None else clip_mesh(dims),
    )
    contract = fc.load_contract(root / "functional.yaml")
    results = verify.verify_mates(contract, settings, only=(mate,))
    assert len(results) == 1
    return results[0]


def codes(result: MateResult) -> set[str]:
    return {r.code for r in result.reasons}


def test_the_weak_clip_fails_because_it_does_not_hold_the_required_load(
    tmp_path: Path,
) -> None:
    res = run_mates(tmp_path)
    assert res.method == "REDUCED_ORDER_2D_FE_CONTACT"
    assert res.verdict == "FAIL" and "RETENTION_BELOW_REQUIRED" in codes(res)
    ext = res.extraction[0]
    assert (
        ext["required_n"] == pytest.approx(REQUIRED_N)
        and ext["retention_n"] < REQUIRED_N
    )
    assert ext["safety_factor"] < 2.0
    text = next(r.text for r in res.reasons if r.code == "RETENTION_BELOW_REQUIRED")
    assert (
        "N" in text and "5" in text
    )  # the sentence carries the computed and the required force


def test_a_clip_with_narrower_mouths_holds_the_load_and_every_number_is_reported(
    tmp_path: Path,
) -> None:
    res = run_mates(tmp_path, dims=STRONG)
    assert res.verdict == "PASS", [r.text for r in res.reasons]
    ext = res.extraction[0]
    assert ext["retention_n"] >= REQUIRED_N and ext["safety_factor"] >= 2.0
    assert 0.0 < res.insertion["peak_force_n"] <= 60.0
    assert 0.0 < res.strain["peak"] < res.strain["allowable"]
    assert (
        res.measured["mouth_width_mm"] < res.measured["tube_diameter_mm"]
    )  # an undercut measured on the mesh
    assert (
        res.measured["seat_gap_mm"] < 0.0
    )  # interference sign convention: negative = overlap
    assert len(res.extraction[0]["curve"]) > 5 and len(res.insertion["curve"]) > 5
    assert any(
        "not full 3D" in text or "REDUCED-ORDER" in text for text in res.limitations
    )


def test_the_stronger_clip_retains_more_than_the_weak_one(tmp_path: Path) -> None:
    weak = run_mates(tmp_path / "a")
    strong = run_mates(tmp_path / "b", dims=STRONG)
    assert strong.extraction[0]["retention_n"] > 1.3 * weak.extraction[0]["retention_n"]
    assert strong.insertion["peak_force_n"] > weak.insertion["peak_force_n"]


def test_geometry_that_does_not_wrap_the_tube_has_no_capture(tmp_path: Path) -> None:
    doc = contract_doc()
    for mate in doc["mates"]:
        mate["fixed"] = {"side": [-1, 0, 0], "depth_mm": 2.4}
    prim = doc["counterparts"]["tube_large"]["primitive"]
    prim["centre_mm"] = [7.65, 6.0, 5.0]
    res = run_mates(tmp_path, doc=doc, mesh=flat_cradle_mesh())
    assert res.verdict == "FAIL" and "NO_CAPTURE" in codes(res)
    assert res.measured["capture_interference_mm"] <= 0.0


def test_a_part_with_no_material_near_the_counterpart_has_no_capture(
    tmp_path: Path,
) -> None:
    doc = contract_doc()
    doc["counterparts"]["tube_large"]["primitive"]["centre_mm"] = [80.0, 80.0, 5.0]
    res = run_mates(tmp_path, doc=doc)
    assert res.verdict == "FAIL" and "NO_CAPTURE" in codes(res)


def test_a_mouth_that_would_break_the_arms_fails_on_elastic_strain(
    tmp_path: Path,
) -> None:
    res = run_mates(
        tmp_path, dims=ClipDims(open_angle_large=35.0, open_angle_small=40.0)
    )
    assert res.verdict == "FAIL" and "STRAIN_EXCEEDED" in codes(res)
    assert res.strain["peak"] > res.strain["allowable"]


@pytest.mark.parametrize("declared", [7.0, 8.25, 9.4])
def test_a_declared_opening_never_overrides_the_mesh(
    tmp_path: Path, declared: float
) -> None:
    plain = run_mates(tmp_path / "plain", dims=STRONG)
    doc = contract_doc(dims=STRONG, expected_opening_mm=declared)
    res = run_mates(tmp_path / "declared", dims=STRONG, doc=doc)
    assert res.verdict == "FAIL" and "OPENING_MISMATCH" in codes(res)
    assert "mesh" in next(r.text for r in res.reasons if r.code == "OPENING_MISMATCH")
    assert res.measured["mouth_width_mm"] == pytest.approx(
        plain.measured["mouth_width_mm"]
    )
    assert res.extraction[0]["retention_n"] == pytest.approx(
        plain.extraction[0]["retention_n"]
    )  # physics untouched


def test_a_declared_opening_that_matches_the_mesh_is_accepted(tmp_path: Path) -> None:
    plain = run_mates(tmp_path / "plain", dims=STRONG)
    doc = contract_doc(
        dims=STRONG, expected_opening_mm=round(plain.measured["mouth_width_mm"], 2)
    )
    res = run_mates(tmp_path / "declared", dims=STRONG, doc=doc)
    assert "OPENING_MISMATCH" not in codes(res) and res.verdict == "PASS"


def test_retention_follows_the_tube_diameter_monotonically(tmp_path: Path) -> None:
    """Teeth: the same clip against a thicker tube grips harder, a thinner one lets go."""
    forces = []
    for i, diameter in enumerate((8.8, 9.0, 9.3)):
        doc = contract_doc(dims=STRONG)
        doc["counterparts"]["tube_large"]["primitive"]["diameter_mm"] = diameter
        forces.append(
            run_mates(tmp_path / str(i), dims=STRONG, doc=doc).extraction[0][
                "retention_n"
            ]
        )
    assert forces[0] < forces[1] < forces[2]


def test_a_declared_diameter_tolerance_makes_retention_worse_and_insertion_harder(
    tmp_path: Path,
) -> None:
    exact = run_mates(tmp_path / "a", dims=STRONG)
    doc = contract_doc(dims=STRONG, tolerance_mm=0.15)
    loose = run_mates(tmp_path / "b", dims=STRONG, doc=doc)
    assert loose.extraction[0]["retention_n"] < exact.extraction[0]["retention_n"]
    assert loose.insertion["peak_force_n"] > exact.insertion["peak_force_n"]
    assert loose.measured["tube_diameter_min_mm"] == pytest.approx(9.0 - 0.15)


def test_the_insertion_force_budget_is_enforced(tmp_path: Path) -> None:
    doc = contract_doc(dims=STRONG, max_insertion_force_n=1.0)
    res = run_mates(tmp_path, dims=STRONG, doc=doc)
    assert res.verdict == "FAIL" and "INSERTION_FORCE_EXCEEDED" in codes(res)


def test_a_load_pushing_the_tube_into_the_back_wall_is_never_a_pass(
    tmp_path: Path,
) -> None:
    doc = contract_doc(dims=STRONG)
    doc["mates"][0]["loads"][0]["direction"] = [-1, 0, 0]
    res = run_mates(tmp_path, dims=STRONG, doc=doc)
    assert res.verdict != "PASS" and codes(res) & {"NO_ESCAPE", "STRAIN_EXCEEDED"}


def test_an_axial_load_is_judged_by_the_friction_capacity_of_the_seated_contact(
    tmp_path: Path,
) -> None:
    doc = contract_doc(dims=STRONG)
    doc["mates"][0]["loads"].append(
        {
            "name": "pull_along_tube",
            "kind": "extraction",
            "direction": [0, 0, 1],
            "force_n": 0.2,
        }
    )
    res = run_mates(tmp_path / "ok", dims=STRONG, doc=doc)
    axial = next(a for a in res.axial if a["load"] == "pull_along_tube")
    assert axial["capacity_n"] > 0.2 * 2.0 and "friction" in axial["method"]
    assert res.verdict == "PASS"
    doc["mates"][0]["loads"][1]["force_n"] = 500.0
    heavy = run_mates(tmp_path / "heavy", dims=STRONG, doc=doc)
    assert heavy.verdict == "FAIL" and "AXIAL_CAPACITY_BELOW_REQUIRED" in codes(heavy)


def test_an_oblique_load_is_unverified_not_guessed(tmp_path: Path) -> None:
    doc = contract_doc(dims=STRONG)
    doc["mates"][0]["loads"][0]["direction"] = [1, 0, 1]
    res = run_mates(tmp_path, dims=STRONG, doc=doc)
    assert res.verdict == "UNVERIFIED" and "OBLIQUE_LOAD" in codes(res)


def test_a_print_axis_that_is_not_the_tube_axis_is_unverified(tmp_path: Path) -> None:
    res = run_mates(
        tmp_path, dims=STRONG, doc=contract_doc(dims=STRONG, print_axis="X")
    )
    assert res.verdict == "UNVERIFIED" and "PRINT_AXIS_MISMATCH" in codes(res)
    assert (
        res.method == "REDUCED_ORDER_2D_FE_CONTACT"
    )  # the backend refused; it did not fake a number
    assert not res.extraction


def test_a_part_that_is_not_prismatic_near_the_tube_is_unverified(
    tmp_path: Path,
) -> None:
    notch = trimesh.creation.box((3.0, 3.0, 3.0))
    notch.apply_translation(
        [STRONG.x_large, STRONG.y_large + STRONG.bore_large / 2 + STRONG.wall / 2, 5.0]
    )
    cut = trimesh.boolean.difference([clip_mesh(STRONG), notch], engine="manifold")
    res = run_mates(tmp_path, dims=STRONG, mesh=cut)
    assert res.verdict == "UNVERIFIED" and "NOT_PRISMATIC" in codes(res)


def test_the_real_clip_with_its_screw_slot_is_analysed_not_refused(
    tmp_path: Path,
) -> None:
    res = run_mates(tmp_path, mesh=clip_mesh(WEAK, slot=True))
    assert res.verdict == "FAIL" and "RETENTION_BELOW_REQUIRED" in codes(res)
    assert res.mesh["dropped_islands"] == 1


def test_an_unsupported_mount_is_unverified_with_the_reason(tmp_path: Path) -> None:
    res = run_mates(tmp_path, doc=contract_doc(mounts=("screw_boss", "c_clip")))
    assert res.verdict == "UNVERIFIED" and "UNSUPPORTED_MOUNT" in codes(res)
    assert (
        res.method == "NONE" and "no physics backend: screw_boss" in res.reasons[0].text
    )


def test_a_counterpart_mesh_that_is_not_a_circle_is_unverified(tmp_path: Path) -> None:
    doc = contract_doc(dims=STRONG)
    doc["counterparts"]["tube_large"] = {"mesh": "vitamins/box.stl", "axis": [0, 0, 1]}
    root = write_project(tmp_path / "p", doc)
    (root / "vitamins").mkdir()
    box = trimesh.creation.box((8.0, 8.0, 10.0))
    box.apply_translation([STRONG.x_large, STRONG.y_large, 5.0])
    box.export(root / "vitamins" / "box.stl")
    contract = fc.load_contract(root / "functional.yaml")
    res = verify.verify_mates(contract, FAST, only=("large_tube",))[0]
    assert res.verdict == "UNVERIFIED" and "NOT_CIRCULAR" in codes(res)


def test_the_retention_force_is_mesh_converged(tmp_path: Path) -> None:
    coarse = run_mates(
        tmp_path / "a",
        dims=STRONG,
        settings=Settings(element_size_mm=0.6, step_mm=0.05),
    )
    fine = run_mates(
        tmp_path / "b",
        dims=STRONG,
        settings=Settings(element_size_mm=0.3, step_mm=0.025),
    )
    a, b = coarse.extraction[0]["retention_n"], fine.extraction[0]["retention_n"]
    assert (
        abs(a - b) / b < 0.10
        and fine.mesh["elements"] > 2 * coarse.mesh["elements"] * 0.9
    )
    assert coarse.verdict == fine.verdict


def test_the_result_serialises_to_plain_json_types(tmp_path: Path) -> None:
    import json

    res = run_mates(tmp_path, dims=STRONG)
    text = json.dumps(res.to_dict(), allow_nan=False)
    data = json.loads(text)
    assert (
        data["verdict"] == res.verdict
        and data["method"] == "REDUCED_ORDER_2D_FE_CONTACT"
    )
    assert copy.deepcopy(data)["extraction"][0]["curve"][0]["s_mm"] == pytest.approx(
        0.0
    )
