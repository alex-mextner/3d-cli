"""Functional regressions that watertightness and an enclosing AABB cannot catch."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from assembly.cover_check import check_cover
from assembly.cover_spec import parse_covers
from assembly.scene import load_scene
from assembly.spec import parse_spec
from assembly_fixtures import box, write_stl
from cover_fixtures import cover_fixture
from errors import InvalidArgument
from errors import MissingDependency


def _hood(tmp_path: Path, *, leak: bool) -> dict[str, Any]:
    from assembly.scene import load_mesh_file, solid_from_mesh

    doc = cover_fixture(tmp_path)
    cover = solid_from_mesh(load_mesh_file(tmp_path / "cover.stl", "cover"), "cover")
    hood = box((10.04, -4.4, 0), (16, 4.4, 9.4)) - box((10, -3, 1.4), (14.6, 3, 8))
    cover = (cover + hood) - box((10.03, -3, 1.4), (11.5, 3, 8))
    if leak:
        cover -= box((12, 2.9, 3), (14, 4.5, 6))
    write_stl(tmp_path / "cover.stl", cover)
    doc["covers"][0]["void_seeds"].append([13, 0, 4])
    return doc


def report(doc: dict[str, Any], tmp: Path) -> dict[str, Any]:
    spec = parse_spec(doc, base_dir=tmp)
    return check_cover(load_scene(spec), spec.covers[0])


def test_complete_supported_shroud_has_geometry_evidence_but_no_physical_claim(
    tmp_path: Path,
) -> None:
    doc = cover_fixture(tmp_path)
    result = report(doc, tmp_path)
    assert result["status"] == "pass", result
    assert len(result["coverage"]) == 4
    assert all(side["missing_wall_area_mm2"] == 0 for side in result["coverage"])
    assert result["physical_fit"] == result["physical_retention"] == "UNVERIFIED"
    assert all(
        contact["interference_mm"] == pytest.approx(0.12, abs=1e-4)
        for contact in result["retention"]["contacts"]
    )
    assert all(
        len(source["source_sha256"]) == 64 and len(source["posed_mesh_sha256"]) == 64
        for source in result["sources"]
    )


@pytest.mark.parametrize("defect", ["short", "missing-side", "roof-window"])
def test_missing_wall_anywhere_from_mouth_to_roof_fails_even_with_correct_bbox(
    tmp_path: Path, defect: str
) -> None:
    result = report(cover_fixture(tmp_path, defect), tmp_path)
    assert result["status"] == "fail"
    assert any(side["missing_wall_area_mm2"] > 1 for side in result["coverage"])


def test_floating_contacts_do_not_count_as_retention(tmp_path: Path) -> None:
    result = report(cover_fixture(tmp_path, "floating-ribs"), tmp_path)
    assert result["status"] == "fail"
    assert all(
        contact["status"] == "fail" for contact in result["retention"]["contacts"]
    )


def test_thin_free_strip_is_not_accepted_as_continuously_backed_rib(
    tmp_path: Path,
) -> None:
    result = report(cover_fixture(tmp_path, "thin-backing"), tmp_path)
    assert result["status"] == "fail"
    assert any(
        "continuous_backing" in contact["reason"]
        for contact in result["retention"]["contacts"]
    )


def test_contact_far_from_roof_is_rejected_by_measured_distance(tmp_path: Path) -> None:
    doc = cover_fixture(tmp_path)
    doc["covers"][0]["retention"]["max_roof_distance_mm"] = 2.0
    result = report(doc, tmp_path)
    assert all(
        contact["roof_distance_mm"] == pytest.approx(3.5, abs=1e-4)
        and "roof_distance" in contact["reason"]
        for contact in result["retention"]["contacts"]
    )


def test_an_arbitrary_opening_box_cannot_hide_a_missing_side(tmp_path: Path) -> None:
    doc = cover_fixture(tmp_path, "missing-side")
    doc["covers"][0]["allowed_openings"] = [
        {
            "face": "-X",
            "part": "body",
            "zone": {"min": [-20, -20, -20], "max": [20, 20, 20]},
            "clearance_mm": 0.1,
            "reason": "oversized box is not occupied evidence",
        }
    ]
    result = report(doc, tmp_path)
    side = result["coverage"][0]
    assert side["status"] == "fail" and side["exempt_area_mm2"] == 0


def test_only_an_actual_occupied_port_is_exempt_with_reported_area(
    tmp_path: Path,
) -> None:
    from assembly.scene import load_mesh_file, solid_from_mesh

    doc = cover_fixture(tmp_path)
    cover = solid_from_mesh(load_mesh_file(tmp_path / "cover.stl", "cover"), "cover")
    port = box((-12, -2, 4), (-9, 2, 8))
    write_stl(tmp_path / "cover.stl", cover - port)
    write_stl(tmp_path / "bridge.stl", port)
    doc["parts"]["bridge"] = {"mesh": "bridge.stl"}
    doc["covers"][0]["allowed_openings"] = [
        {
            "face": "-X",
            "part": "bridge",
            "zone": {"min": [-12, -2, 4], "max": [-9, 2, 8]},
            "clearance_mm": 0.05,
            "reason": "the existing bridge passes through this wall",
        }
    ]
    result = report(doc, tmp_path)
    assert result["status"] == "pass", result
    assert 16 < result["coverage"][0]["exempt_area_mm2"] < 17
    import hashlib

    doc["parts"]["bridge"]["role"] = "stand_in"
    assert report(doc, tmp_path)["status"] == "fail"
    doc["covers"][0]["source_sha256"] = {
        "bridge": hashlib.sha256((tmp_path / "bridge.stl").read_bytes()).hexdigest()
    }
    assert report(doc, tmp_path)["status"] == "pass"
    doc["covers"][0]["source_sha256"]["bridge"] = "0" * 64
    assert report(doc, tmp_path)["status"] == "fail"


@pytest.mark.parametrize(
    "path,value",
    [
        (("physical_retention",), "PASS"),
        (("retention", "mechanism"), "snap"),
        (("retention", "min_interference_mm"), 0),
        (("fit_tolerance_mm",), float("nan")),
        (("min_wall_mm",), 0.00001),
    ],
)
def test_claims_unknown_keys_and_invalid_tolerances_are_not_evidence(
    tmp_path: Path, path: tuple[str, ...], value: Any
) -> None:
    doc = cover_fixture(tmp_path)
    node = doc["covers"][0]
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(InvalidArgument):
        parse_covers(doc["covers"], doc["parts"])


def test_contract_and_posed_geometry_have_separate_fingerprints(tmp_path: Path) -> None:
    doc = cover_fixture(tmp_path)
    first = report(doc, tmp_path)
    moved = deepcopy(doc)
    moved["parts"]["cover"]["pose"] = {"translate": [0.1, 0, 0]}
    second = report(moved, tmp_path)
    assert first["contract_sha256"] == second["contract_sha256"]
    assert first["sources"][1]["source_sha256"] == second["sources"][1]["source_sha256"]
    assert (
        first["sources"][1]["posed_mesh_sha256"]
        != second["sources"][1]["posed_mesh_sha256"]
    )


def test_closed_outer_hood_is_coverage_without_an_empty_opening_exemption(
    tmp_path: Path,
) -> None:
    result = report(_hood(tmp_path, leak=False), tmp_path)
    assert result["status"] == "pass", result
    assert all(seed["status"] == "pass" for seed in result["enclosed_voids"])
    assert not any(side["exempt_area_mm2"] for side in result["coverage"])


def test_closed_front_does_not_hide_a_leak_in_an_adjacent_hood_wall(
    tmp_path: Path,
) -> None:
    result = report(_hood(tmp_path, leak=True), tmp_path)
    assert all(side["status"] == "pass" for side in result["coverage"]), result
    assert result["status"] == "fail"
    assert result["enclosed_voids"][1]["reason"] == "void connects to exterior air"


def test_enclosure_seeds_are_required_and_cannot_lie_inside_material(
    tmp_path: Path,
) -> None:
    doc = cover_fixture(tmp_path)
    doc["covers"][0]["void_seeds"] = []
    with pytest.raises(InvalidArgument):
        parse_spec(doc, base_dir=tmp_path)
    doc["covers"][0]["void_seeds"] = [[0, 0, 6]]
    result = report(doc, tmp_path)
    assert result["status"] == "fail"
    assert "inside solid" in result["enclosed_voids"][0]["reason"]


def test_external_reference_needs_a_matching_pin(tmp_path: Path) -> None:
    import hashlib

    doc = cover_fixture(tmp_path)
    doc["parts"]["body"]["role"] = "stand_in"
    assert report(doc, tmp_path)["status"] == "fail"
    doc["covers"][0]["source_sha256"] = {
        "body": hashlib.sha256((tmp_path / "body.stl").read_bytes()).hexdigest()
    }
    assert report(doc, tmp_path)["status"] == "pass"
    doc["covers"][0]["source_sha256"]["body"] = "0" * 64
    assert report(doc, tmp_path)["status"] == "fail"


@pytest.mark.parametrize(("clearance", "status"), [(0.08, "pass"), (0.06, "fail")])
def test_port_clearance_can_extend_beyond_its_nominal_component_bounds(
    tmp_path: Path,
    clearance: float,
    status: str,
) -> None:
    from assembly.scene import load_mesh_file, solid_from_mesh

    doc = cover_fixture(tmp_path)
    cover = solid_from_mesh(load_mesh_file(tmp_path / "cover.stl", "cover"), "cover")
    write_stl(
        tmp_path / "cover.stl", cover - box((-12.05, -2.05, 3.95), (-8.95, 2.05, 8.05))
    )
    write_stl(tmp_path / "bridge.stl", box((-12, -2, 4), (-9, 2, 8)))
    doc["parts"]["bridge"] = {"mesh": "bridge.stl"}
    doc["covers"][0]["allowed_openings"] = [
        {
            "face": "-X",
            "part": "bridge",
            "zone": {"min": [-12, -2, 4], "max": [-9, 2, 8]},
            "clearance_mm": clearance,
            "reason": "real component plus its assembly clearance",
        }
    ]
    assert report(doc, tmp_path)["status"] == status


def test_old_geometry_backend_is_a_structured_missing_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from assembly import cover_check

    monkeypatch.setattr(cover_check, "m3", SimpleNamespace(Manifold=object))
    with pytest.raises(MissingDependency) as error:
        cover_check._require_geometry()
    assert error.value.exit_code == 127
