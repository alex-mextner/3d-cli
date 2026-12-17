"""`3d prep --tower-xy`: a plate too wide for an automatic prime-tower spot is built with the corner given by hand."""

from __future__ import annotations

from pathlib import Path

import pytest
import trimesh
from test_prep_project3mf import BASE, FILAMENTS, box, settings

from errors import InvalidArgument
from prep import cli as prep_cli
from prep.layers import parse_profile_text, profile_text_of
from prep.contracts import Assign, Part
from prep.pipeline import Pipeline, PrepConfig, PrepOutcome, StepRecord
from prep.project3mf import ProjectSpec, build_project

COLOURS = """\
filaments:
  - {slot: 1, key: W, name: White PLA, hex: '#FFFFFF'}
  - {slot: 2, key: G, name: Green PLA, hex: '#2E9E55'}
default: {key: W}
landmarks:
  plate: {box: [-80, 80, -130, 130, -1, 10]}
regions:
  - {name: plate, landmark: plate, assign: {mix: WG}}
"""
SKIP = frozenset({"repair", "fit", "stability", "slice", "gates", "proof"})


def make(argv: list[str]) -> PrepConfig:
    ns, extra = prep_cli.build_parser().parse_known_args(argv)
    assert not extra
    return prep_cli.make_config(ns)


def wide_plate(path: Path) -> Path:
    """146 x 238 mm on the 270 mm bed: the 60 mm tower square fits beside it on neither side."""
    plate = trimesh.creation.box((146, 238, 6))
    plate.apply_translation([0, 0, 3])
    plate.export(path)
    return path


def run(cfg: PrepConfig) -> PrepOutcome:
    return Pipeline(cfg, log=lambda _m: None).run()


def project_record(out: PrepOutcome) -> StepRecord:
    record = out.record("project")
    assert record is not None
    return record


def wide_spec(**kw: object) -> ProjectSpec:
    return ProjectSpec(
        name="wide",
        parts=[
            Part("plate", box((146, 238, 6), (0, 0, 3)), Assign(key="K")),
            Part("cap", box((20, 20, 4), (0, 0, 8)), Assign(mix="WG")),
        ],
        filaments=list(FILAMENTS),
        process_preset="0.20mm Standard @Snapmaker U1 (0.4 nozzle)",
        **kw,  # type: ignore[arg-type]
    )


def test_the_flag_becomes_the_tower_corner(tmp_path: Path) -> None:
    model = wide_plate(tmp_path / "plate.stl")
    assert make([str(model), "--tower-xy", "20,120.5"]).tower_xy == (20.0, 120.5)
    assert make([str(model)]).tower_xy is None


def test_a_spec_file_sets_the_corner_and_the_flag_wins(tmp_path: Path) -> None:
    model = wide_plate(tmp_path / "plate.stl")
    spec = tmp_path / "prep.yaml"
    spec.write_text("process:\n  tower_xy: [10, 20]\n")
    assert make([str(model), "--spec", str(spec)]).tower_xy == (10.0, 20.0)
    flagged = make([str(model), "--spec", str(spec), "--tower-xy", "30,40"])
    assert flagged.tower_xy == (30.0, 40.0)


@pytest.mark.parametrize("bad", ["20", "a,b", "1,2,3", ""])
def test_a_malformed_corner_names_the_accepted_form(tmp_path: Path, bad: str) -> None:
    model = wide_plate(tmp_path / "plate.stl")
    with pytest.raises(InvalidArgument, match="X,Y"):
        make([str(model), "--tower-xy", bad])


def test_a_plate_with_no_free_square_has_no_automatic_tower_spot(
    tmp_path: Path,
) -> None:
    with pytest.raises(InvalidArgument, match="prime tower"):
        build_project(wide_spec(), tmp_path / "wide.3mf", base_settings=BASE)


def test_an_explicit_corner_builds_the_wide_plate(tmp_path: Path) -> None:
    out = tmp_path / "wide.3mf"
    manifest = build_project(wide_spec(tower_xy=(20.0, 120.0)), out, base_settings=BASE)
    cfg = settings(out)
    assert manifest.data["tower_xy"] == [20.0, 120.0]
    assert [float(cfg["wipe_tower_x"][0]), float(cfg["wipe_tower_y"][0])] == [  # type: ignore[index]
        20.0,
        120.0,
    ]


def test_the_prep_flow_hands_the_corner_to_the_project_step(tmp_path: Path) -> None:
    model = wide_plate(tmp_path / "plate.stl")
    colours = tmp_path / "colors.yaml"
    colours.write_text(COLOURS)
    base = {"orient": "keep", "adapt": False, "pitch": 0.5, "skip": SKIP}

    refused = project_record(
        run(PrepConfig(model=model, out=tmp_path / "a", colors=colours, **base))  # type: ignore[arg-type]
    )
    assert refused.verdict == "FAIL" and "prime tower" in refused.summary

    placed = project_record(
        run(
            PrepConfig(
                model=model,
                out=tmp_path / "b",
                colors=colours,
                tower_xy=(20.0, 120.0),
                **base,  # type: ignore[arg-type]
            )
        )
    )
    assert placed.verdict != "FAIL", placed.summary
    assert placed.result["tower_xy"] == [20.0, 120.0]


def test_a_constant_height_plan_still_writes_three_points() -> None:
    """Orca's 3MF importer drops a profile of four values or fewer, and the slicer then prints uniform default layers."""
    text = profile_text_of([(0.0, 0.08), (53.1262, 0.08)])
    values = text.strip().split("|")[1].split(";")
    assert len(values) == 6 and len(values) > 4
    object_id, points = parse_profile_text(text)
    assert object_id == 1
    assert points[0] == (0.0, 0.08) and points[-1] == (53.1262, 0.08)
    assert all(h == 0.08 for _, h in points)
    assert profile_text_of([(0.0, 0.08), (5.0, 0.12), (10.0, 0.16)]).count(";") == 5
