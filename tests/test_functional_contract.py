"""`3d.functional/1`: the declarative contract of what a part must hold. Every error names its YAML path."""

from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

import pytest
import yaml

from errors import InputNotFound, InvalidArgument
from functional import contract as fc
from functional import project as fp
from functional_fixtures import contract_doc, write_project


def parse(doc: dict[str, Any], tmp_path: Path) -> fc.FunctionalContract:
    return fc.parse_contract(doc, base_dir=tmp_path)


def message(exc: pytest.ExceptionInfo[InvalidArgument]) -> str:
    return exc.value.render(color=False)


def test_valid_contract_exposes_its_mates_loads_and_limits(tmp_path: Path) -> None:
    contract = parse(contract_doc(), tmp_path)
    assert contract.material == "PLA" and contract.print_axis == (0.0, 0.0, 1.0)
    assert [m.name for m in contract.mates] == ["large_tube", "small_tube"]
    large = contract.mate("large_tube")
    assert (
        large.mount == "c_clip"
        and large.part == "clip"
        and large.counterpart == "tube_large"
    )
    assert large.insertion_direction == (-1.0, 0.0, 0.0)
    assert large.loads[0].direction == (1.0, 0.0, 0.0) and large.loads[0].force_n == 5.0
    assert (
        large.limits.safety_factor == 2.0 and large.limits.max_insertion_force_n == 60.0
    )
    assert (large.friction.retention, large.friction.insertion) == (0.15, 0.3)
    assert contract.parts["clip"].required_mates == ("large_tube", "small_tube")
    prim = contract.counterparts["tube_large"].primitive
    assert prim is not None and prim.diameter_mm == 9.0 and "owner SPEC" in prim.source


def test_the_contract_must_declare_its_schema(tmp_path: Path) -> None:
    doc = contract_doc()
    del doc["schema"]
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "schema" in message(exc) and "3d.functional/1" in message(exc)
    doc["schema"] = "3d.assembly/1"
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "3d.functional/1" in message(exc)


def test_unknown_keys_are_refused_with_the_accepted_keys(tmp_path: Path) -> None:
    doc = contract_doc()
    doc["mates"][0]["mont"] = "c_clip"
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    text = message(exc)
    assert (
        "mates[0].mont" in text and "mount" in text
    )  # the path, and the accepted key list


def test_a_mate_must_reference_a_declared_counterpart(tmp_path: Path) -> None:
    doc = contract_doc()
    doc["mates"][1]["counterpart"] = "tube_huge"
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    text = message(exc)
    assert (
        "mates[1].counterpart" in text and "tube_large" in text and "tube_small" in text
    )


def test_a_mate_must_reference_a_declared_part(tmp_path: Path) -> None:
    doc = contract_doc()
    doc["mates"][0]["part"] = "lid"
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "mates[0].part" in message(exc) and "clip" in message(exc)


def test_a_part_cannot_require_an_undeclared_mate(tmp_path: Path) -> None:
    doc = contract_doc()
    doc["parts"]["clip"]["mates"].append("third_tube")
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "parts.clip.mates[2]" in message(exc) and "large_tube" in message(exc)


def test_a_required_mate_must_belong_to_the_part_that_requires_it(
    tmp_path: Path,
) -> None:
    doc = contract_doc()
    doc["parts"]["lid"] = {
        "kind": "cover",
        "mesh": "print/lid.stl",
        "mates": ["large_tube"],
    }
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "parts.lid.mates[0]" in message(exc)


def test_a_primitive_counterpart_needs_a_source_note(tmp_path: Path) -> None:
    doc = contract_doc()
    del doc["counterparts"]["tube_large"]["primitive"]["source"]
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "counterparts.tube_large.primitive.source" in message(exc)
    doc["counterparts"]["tube_large"]["primitive"]["source"] = "  "
    with pytest.raises(InvalidArgument):
        parse(doc, tmp_path)


def test_a_counterpart_is_a_mesh_or_a_primitive_never_both_or_neither(
    tmp_path: Path,
) -> None:
    doc = contract_doc()
    doc["counterparts"]["tube_large"]["mesh"] = "vitamins/tube.stl"
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert (
        "counterparts.tube_large" in message(exc)
        and "mesh" in message(exc)
        and "primitive" in message(exc)
    )
    doc["counterparts"]["tube_large"] = {}
    with pytest.raises(InvalidArgument):
        parse(doc, tmp_path)


@pytest.mark.parametrize("bad", [0.0, -1.0, math.nan, math.inf, "9mm", True])
def test_diameters_must_be_finite_and_positive(tmp_path: Path, bad: Any) -> None:
    doc = contract_doc()
    doc["counterparts"]["tube_large"]["primitive"]["diameter_mm"] = bad
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "counterparts.tube_large.primitive.diameter_mm" in message(exc)


@pytest.mark.parametrize("bad", [0.0, -5.0, math.nan, math.inf, None])
def test_load_forces_must_be_finite_and_positive(tmp_path: Path, bad: Any) -> None:
    doc = contract_doc()
    doc["mates"][0]["loads"][0]["force_n"] = bad
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "mates[0].loads[0].force_n" in message(exc)


@pytest.mark.parametrize(
    "bad", [[0, 0, 0], [math.nan, 0, 1], [1, 2], "sideways", [math.inf, 0, 0]]
)
def test_directions_must_be_finite_non_zero_vectors(tmp_path: Path, bad: Any) -> None:
    doc = contract_doc()
    doc["mates"][0]["loads"][0]["direction"] = bad
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "mates[0].loads[0].direction" in message(exc)


@pytest.mark.parametrize(
    "path, bad",
    [
        (("limits", "safety_factor"), 0.0),
        (("limits", "safety_factor"), 0.5),
        (("limits", "safety_factor"), math.nan),
        (("limits", "max_insertion_force_n"), -1.0),
        (("limits", "strain_fraction"), 1.5),
        (("friction", "retention"), -0.1),
        (("friction", "insertion"), math.inf),
        (("fixed", "depth_mm"), 0.0),
    ],
)
def test_limits_friction_and_support_numbers_are_validated(
    tmp_path: Path, path: tuple[str, str], bad: Any
) -> None:
    doc = contract_doc()
    doc["mates"][0][path[0]][path[1]] = bad
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert f"mates[0].{path[0]}.{path[1]}" in message(exc)


def test_a_load_kind_other_than_extraction_is_refused_with_the_accepted_kinds(
    tmp_path: Path,
) -> None:
    doc = contract_doc()
    doc["mates"][0]["loads"][0]["kind"] = "torsion"
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "mates[0].loads[0].kind" in message(exc) and "extraction" in message(exc)


def test_a_mate_without_a_load_case_is_refused(tmp_path: Path) -> None:
    doc = contract_doc()
    doc["mates"][0]["loads"] = []
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "mates[0].loads" in message(exc)


def test_an_unknown_material_is_not_a_schema_error_but_the_part_kind_is(
    tmp_path: Path,
) -> None:
    doc = contract_doc()
    doc["parts"]["clip"]["kind"] = "widget"
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    text = message(exc)
    assert "parts.clip.kind" in text and "clip" in text and "cover" in text


def test_attachment_kinds_are_a_table_and_a_part_may_declare_no_mates_at_parse_time(
    tmp_path: Path,
) -> None:
    assert {"clip", "cover", "bracket", "hook", "holder", "mount"} <= set(
        fc.ATTACHMENT_KINDS
    )
    assert "body" in fc.FREESTANDING_KINDS and not set(fc.FREESTANDING_KINDS) & set(
        fc.ATTACHMENT_KINDS
    )
    doc = contract_doc()
    doc["parts"]["clip"]["mates"] = []
    contract = parse(
        doc, tmp_path
    )  # the VERDICT is MISSING_CONTRACT, not a parse error
    assert contract.parts["clip"].required_mates == ()


def test_unsupported_mounts_parse_so_they_can_be_reported_unverified(
    tmp_path: Path,
) -> None:
    doc = contract_doc(mounts=("screw_boss", "teleporter"))
    contract = parse(doc, tmp_path)
    assert [m.mount for m in contract.mates] == ["screw_boss", "teleporter"]
    assert "c_clip" in fc.SUPPORTED_MOUNTS and "snap_hook" in fc.SUPPORTED_MOUNTS
    assert "screw_boss" not in fc.SUPPORTED_MOUNTS
    doc["mates"][0]["mount"] = 7
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "mates[0].mount" in message(exc)


def test_the_print_axis_is_a_signed_axis_or_a_vector(tmp_path: Path) -> None:
    assert parse(contract_doc(print_axis="Y"), tmp_path).print_axis == (0.0, 1.0, 0.0)
    doc = contract_doc()
    doc["print"]["axis"] = "up"
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "print.axis" in message(exc)
    del doc["print"]
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "print" in message(exc)


def test_expected_opening_is_an_optional_positive_number(tmp_path: Path) -> None:
    contract = parse(contract_doc(expected_opening_mm=8.75), tmp_path)
    assert contract.mate("large_tube").expected_opening_mm == 8.75
    assert contract.mate("small_tube").expected_opening_mm is None
    doc = contract_doc()
    doc["mates"][0]["expected_opening_mm"] = -2
    with pytest.raises(InvalidArgument):
        parse(doc, tmp_path)


def test_the_canonical_hash_ignores_key_order_and_follows_every_value(
    tmp_path: Path,
) -> None:
    doc = contract_doc()
    base = fc.contract_sha256(parse(doc, tmp_path))
    shuffled = copy.deepcopy(doc)
    shuffled["mates"][0] = dict(reversed(list(shuffled["mates"][0].items())))
    shuffled = dict(reversed(list(shuffled.items())))
    assert fc.contract_sha256(parse(shuffled, tmp_path)) == base
    for mutate in (
        lambda d: d["mates"][0]["loads"][0].__setitem__("force_n", 6.0),
        lambda d: d["counterparts"]["tube_large"]["primitive"].__setitem__(
            "diameter_mm", 9.1
        ),
        lambda d: d.__setitem__("material", "PETG"),
        lambda d: d["mates"][1]["friction"].__setitem__("retention", 0.3),
    ):
        changed = copy.deepcopy(doc)
        mutate(changed)
        assert fc.contract_sha256(parse(changed, tmp_path)) != base


def test_load_contract_names_the_yaml_path_of_a_missing_mesh(tmp_path: Path) -> None:
    root = write_project(tmp_path / "p")
    (root / "print" / "clip.stl").unlink()
    with pytest.raises(InputNotFound) as exc:
        fc.load_contract(root / "functional.yaml")
    text = exc.value.render(color=False)
    assert "parts.clip.mesh" in text and "clip.stl" in text


def test_load_contract_names_the_yaml_path_of_a_missing_counterpart_mesh(
    tmp_path: Path,
) -> None:
    root = write_project(tmp_path / "p")
    doc = yaml.safe_load((root / "functional.yaml").read_text())
    doc["counterparts"]["tube_large"] = {
        "mesh": "vitamins/tube.stl",
        "axis": [0, 0, 1],
        "tolerance_mm": 0.05,
    }
    (root / "functional.yaml").write_text(yaml.safe_dump(doc))
    with pytest.raises(InputNotFound) as exc:
        fc.load_contract(root / "functional.yaml")
    assert "counterparts.tube_large.mesh" in exc.value.render(color=False)


def test_a_mesh_counterpart_declares_its_axis_and_a_primitive_does_not_repeat_it(
    tmp_path: Path,
) -> None:
    doc = contract_doc()
    doc["counterparts"]["tube_large"] = {"mesh": "vitamins/tube.stl"}
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "counterparts.tube_large.axis" in message(exc)
    doc["counterparts"]["tube_large"] = {"mesh": "vitamins/tube.stl", "axis": "+Z"}
    contract = parse(doc, tmp_path)
    assert contract.counterparts["tube_large"].axis_vector == (0.0, 0.0, 1.0)
    doc = contract_doc()
    doc["counterparts"]["tube_large"]["axis"] = [0, 0, 1]
    with pytest.raises(InvalidArgument) as exc:
        parse(doc, tmp_path)
    assert "counterparts.tube_large.axis" in message(exc)


def test_load_contract_rejects_a_file_that_is_not_yaml_or_not_a_mapping(
    tmp_path: Path,
) -> None:
    bad = tmp_path / "functional.yaml"
    bad.write_text("- just\n- a list\n")
    with pytest.raises(InvalidArgument):
        fc.load_contract(bad)
    bad.write_text("schema: [unclosed\n")
    with pytest.raises(InvalidArgument):
        fc.load_contract(bad)
    with pytest.raises(InputNotFound):
        fc.load_contract(tmp_path / "missing.yaml")


# ---- project linkage: 3d.yaml `functional:` key, auto-discovery, attachment kinds ----------------------------------


def test_locate_follows_the_functional_key_of_3d_yaml(tmp_path: Path) -> None:
    root = write_project(tmp_path / "p")
    found = fp.locate(root)
    assert (
        found.project is not None
        and found.contract_path == (root / "functional.yaml").resolve()
    )
    assert found.attachment_parts == {"clip": "clip"}


def test_locate_finds_functional_yaml_next_to_3d_yaml_without_the_key(
    tmp_path: Path,
) -> None:
    root = write_project(tmp_path / "p", functional_key=False)
    found = fp.locate(root / "3d.yaml")
    assert found.contract_path == (root / "functional.yaml").resolve()


def test_locate_a_contract_file_has_no_project(tmp_path: Path) -> None:
    root = write_project(tmp_path / "p")
    found = fp.locate(root / "functional.yaml")
    assert (
        found.project is None
        and found.contract_path == (root / "functional.yaml").resolve()
    )


def test_a_functional_key_pointing_nowhere_is_input_not_found(tmp_path: Path) -> None:
    root = write_project(tmp_path / "p")
    (root / "functional.yaml").unlink()
    with pytest.raises(InputNotFound) as exc:
        fp.locate(root)
    assert "functional" in exc.value.render(color=False)


def test_a_project_without_contract_reports_its_attachment_parts(
    tmp_path: Path,
) -> None:
    root = write_project(tmp_path / "p", functional_key=False)
    (root / "functional.yaml").unlink()
    found = fp.locate(root)
    assert found.contract_path is None and found.attachment_parts == {"clip": "clip"}


def test_only_declared_attachment_kinds_count(tmp_path: Path) -> None:
    root = write_project(tmp_path / "p", project_kind="body", functional_key=False)
    (root / "functional.yaml").unlink()
    assert fp.locate(root).attachment_parts == {}
    root2 = write_project(tmp_path / "q", project_kind=None, functional_key=False)
    (root2 / "functional.yaml").unlink()
    assert fp.locate(root2).attachment_parts == {}


def test_an_unknown_3d_yaml_part_kind_is_refused_with_the_accepted_kinds(
    tmp_path: Path,
) -> None:
    root = write_project(tmp_path / "p", project_kind="widget")
    with pytest.raises(InvalidArgument) as exc:
        fp.locate(root)
    text = exc.value.render(color=False)
    assert "parts.clip.kind" in text and "clip" in text and "body" in text


def test_the_contract_part_must_exist_in_3d_yaml_with_the_same_kind(
    tmp_path: Path,
) -> None:
    root = write_project(tmp_path / "p", project_kind="cover")
    found = fp.locate(root)
    contract = fc.load_contract(found.contract_path) if found.contract_path else None
    assert contract is not None
    with pytest.raises(InvalidArgument) as exc:
        fp.cross_check(found, contract)
    assert "parts.clip.kind" in exc.value.render(color=False)
    doc = contract_doc()
    doc["parts"]["bracket"] = {"kind": "bracket", "mesh": "print/clip.stl", "mates": []}
    root2 = write_project(tmp_path / "q", doc)
    found2 = fp.locate(root2)
    loaded = fc.load_contract(root2 / "functional.yaml")
    with pytest.raises(InvalidArgument) as exc:
        fp.cross_check(found2, loaded)
    assert "parts.bracket" in exc.value.render(color=False)
