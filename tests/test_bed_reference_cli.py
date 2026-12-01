"""`3d printer bed reference NAME` — list, --show, --check, --reset, --capture --heights (issue #789).

In-process through `bed_state.main` with the real store of references in a temporary data dir (the real U1 frames of
tests/data/bed) and the fake printer / camera of the bed tests. No network, no real printer: list / --show / --check /
--reset read and write only the reference directory; `--capture --heights` is driven through a fake Moonraker object.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")
import bed_refs  # noqa: E402
import bed_refselect as RS  # noqa: E402
import bed_reference_heights as H  # noqa: E402
import bed_state as B  # noqa: E402
from errors import InvalidArgument, UsageError  # noqa: E402
from printer_ops.bed import bed_config, refs_dir  # noqa: E402
from printer_ops.devices import get_device  # noqa: E402
from test_bed_light import PIN, LightPrinter  # noqa: E402
from test_bed_view import CFG as VIEW_CFG, DATA, device, xdg  # noqa: E402, F401  (xdg: the autouse temporary XDG dirs)

from dataclasses import replace  # noqa: E402 — optional image dependencies above

CFG = replace(VIEW_CFG, reference_park_xy=(100.0, 100.0))  # declared parked position of the fake

LIT = {"found": True, "switched": True, "on_for_frame": True, "verified_on": True}
DEVICES = """u1:
  adapter: moonraker
  host: 127.0.0.1
  port: 1
  model: Snapmaker U1
  watch:
    vision: {snapshot: "http://127.0.0.1:1/?action=snapshot"}
    bed: {enabled: true, auto_view: true}
"""


@pytest.fixture(autouse=True)
def config(xdg: Path) -> None:  # noqa: F811 — the imported pytest fixture, used as its parameter
    d = xdg / "config" / "3d-cli"
    d.mkdir(parents=True, exist_ok=True)
    (d / "printer-devices.yaml").write_text(DEVICES, encoding="utf-8")


def seed(z: float, name: str, **kw: Any) -> dict[str, Any]:
    """Capture through the CONFIGURED printer: its camera source is part of the reference's identity, so a record made
    for another device object would be INCOMPATIBLE with the one the CLI reads."""
    from reference_conditions_fixtures import seed_reference
    kw.setdefault("light_check", lambda: LIT)
    kw.setdefault("provenance", bed_refs.provenance("operator-capture", "test", why="TEST: plate inspected clear"))
    dev = get_device("u1")
    return seed_reference(dev, bed_config(dev), (DATA / name).read_bytes(), z, time.time(), **kw)



def test_a_reference_of_another_camera_source_is_incompatible_not_valid(
    capsys: pytest.CaptureFixture[str],
    xdg: Path,  # noqa: F811 — the imported pytest fixture, used as its parameter
) -> None:
    """The same printer name with another camera (another snapshot URL) is another camera: the stored picture says
    nothing about what that camera sees, so the job watch must not take it for a clear bed."""
    seed(10.0, "u1_z10_clear_ref.jpg")
    code, out = run(capsys)
    assert code == 0 and "VALID" in out and "job watch: USABLE" in out
    cfg = xdg / "config" / "3d-cli" / "printer-devices.yaml"
    cfg.write_text(
        DEVICES.replace("127.0.0.1:1/?action", "127.0.0.2:1/?action"), encoding="utf-8"
    )
    code, out = run(capsys)
    assert (
        code == 0 and "INCOMPATIBLE" in out.upper() and "job watch: USABLE" not in out
    )


def make_legacy(ref: dict[str, Any]) -> None:
    """What the owner's records before #789 look like: no schema, id, validation, provenance or light check."""
    path = Path(ref["path"]).with_suffix(".json")
    meta = json.loads(path.read_text())
    for k in (
        "schema",
        "id",
        "image",
        "validation",
        "provenance",
        "light_check",
        "z_detail",
        "camera",
        "printer",
        "printer_model",
        "captured_at",
        "generation",
        "batch",
        "capture_conditions",
    ):
        meta.pop(k, None)
    path.write_text(json.dumps(meta), encoding="utf-8")


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = B.main(["reference", "u1", *argv])
    return code, capsys.readouterr().out


def tree(d: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p.relative_to(d)): (p.stat().st_mtime_ns, p.stat().st_size)
        for p in sorted(d.rglob("*"))
        if p.is_file()
    }


# ---- list -------------------------------------------------------------------------------------------


def test_list_names_the_status_and_whether_the_job_watch_may_use_each_without_writing_anything(
    capsys: pytest.CaptureFixture[str],
) -> None:
    good = seed(10.0, "u1_z10_clear_ref.jpg")
    old = seed(200.0, "u1_z200_clear_ref.jpg")
    make_legacy(old)
    before = tree(refs_dir("u1"))
    code, out = run(capsys)
    assert code == 0 and tree(refs_dir("u1")) == before  # reading never writes
    assert (
        "VALID" in out
        and "job watch: USABLE" in out
        and "UNVALIDATED" in out
        and "not usable" in out
    )
    assert (
        good["id"] in out
        and "legacy record" in out
        and "BLIND" not in out.splitlines()[0]
    )
    code, out = run(capsys, "--json")
    rows = {r["z"]: r for r in json.loads(out)}
    assert (
        rows[10.0]["status"] == "valid"
        and rows[10.0]["job_watch"]["usable"] is True
        and rows[10.0]["light_verified"] is True
    )
    assert (
        rows[200.0]["status"] == "unvalidated"
        and rows[200.0]["job_watch"]["usable"] is False
    )
    assert rows[200.0]["id"] == bed_refs.reference_id(
        (DATA / "u1_z200_clear_ref.jpg").read_bytes()
    )  # a legacy id is its picture's


def test_list_uses_the_inventory_the_job_watch_selects_from(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed(10.0, "u1_z10_clear_ref.jpg")
    seed(
        70.0,
        "u1_z200_clear_ref_1016.jpg",
        light_check=lambda: {
            "found": True,
            "switched": True,
            "on_for_frame": True,
            "verified_on": None,
        },
    )
    seed(200.0, "u1_z200_clear_ref.jpg", provenance=None)
    _, out = run(capsys, "--json")
    listed = {r["id"] for r in json.loads(out) if r["job_watch"]["usable"]}
    dev = get_device("u1")
    from printer_ops.bed import bed_config

    inventory = RS.inventory(dev, bed_config(dev), None, time.time())
    assert not isinstance(inventory, str)
    assert (
        listed == {str(e.assessment.id) for e in inventory if e.why_not is None}
        and len(listed) == 1
    )


def test_list_with_no_references_says_the_fix(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out = run(capsys)
    assert code == 0 and "no references for u1" in out and "--capture --heights" in out


# ---- show -------------------------------------------------------------------------------------------


def test_show_prints_the_record_and_writes_an_overlay_and_a_sheet_without_touching_the_store(
    capsys: pytest.CaptureFixture[str],
    xdg: Path,  # noqa: F811 — the imported pytest fixture, used as its parameter
) -> None:
    ref = seed(10.0, "u1_z10_clear_ref.jpg")
    seed(200.0, "u1_z200_clear_ref.jpg")
    before = tree(refs_dir("u1"))
    code, out = run(capsys, "--show", "--id", ref["id"][:8], "--sheet")
    assert code == 0 and tree(refs_dir("u1")) == before
    for word in (
        "VALID",
        ref["path"],
        "requested 10.0, settled 10.0 (fixture-telemetry)",
        "read on after the settle True",
        "validation:  PASS",
        "operator-capture",
        "generation:  captured under 0, ledger now 0",
        "job watch:   usable",
        "overlay:",
        "contact sheet:",
    ):
        assert word in out, word
    code, out = run(
        capsys, "--show", "--z", "200", "--json", "--sheet", str(xdg / "sheet.jpg")
    )
    doc = json.loads(out)
    [row] = doc["references"]
    assert (
        row["z"] == 200.0
        and row["path"].endswith("plate-z200.0-on.jpg")
        and Path(row["overlay"]).is_file()
    )
    assert (
        doc["sheet"] == str(xdg / "sheet.jpg")
        and cv2.imread(doc["sheet"]).shape[1] >= 320
    )
    assert (
        cv2.imread(row["overlay"]).shape == cv2.imread(row["path"]).shape
    )  # the overlay is drawn on the raw size
    assert (DATA / "u1_z200_clear_ref.jpg").read_bytes() == Path(
        row["path"]
    ).read_bytes()


def test_show_works_on_a_legacy_record_and_never_calls_it_valid(
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = seed(200.0, "u1_z200_clear_ref.jpg")
    make_legacy(old)
    code, out = run(capsys, "--show", "--z", "200")
    assert (
        code == 0
        and "UNVALIDATED" in out
        and "VALID " not in out.replace("UNVALIDATED", "")
    )
    assert (
        "legacy record: no hash recorded" in out
        and "never verified" in out
        and "none: nobody vouched" in out
    )


def test_show_refuses_an_unknown_id_and_a_z_list(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed(10.0, "u1_z10_clear_ref.jpg")
    with pytest.raises(UsageError, match="no reference with id"):
        run(capsys, "--show", "--id", "deadbeef")
    with pytest.raises(UsageError, match="one Z"):
        run(capsys, "--show", "--z", "10,20")


# ---- check ------------------------------------------------------------------------------------------


def test_check_validates_the_pixels_and_never_decides_the_bed_was_empty(
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = seed(10.0, "u1_z10_clear_ref.jpg")
    make_legacy(old)
    code, out = run(capsys, "--check", "--z", "10", "--json")
    [row] = json.loads(out)
    assert code == 0 and row["ok"] is True and row["upgraded"] is True
    assert row["status"] == "unvalidated" and any(
        "provenance" in r for r in row["status_reasons"]
    )  # pixels say usable, not empty
    meta = json.loads(Path(old["path"]).with_suffix(".json").read_text())
    assert (
        meta["schema"] == 2
        and meta["validation"]["ok"] is True
        and "provenance" not in meta
    )


def test_check_confirm_empty_records_the_owners_word_but_a_legacy_light_stays_unverified(
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = seed(
        10.0, "u1_z10_clear_ref.jpg", light_state=lambda: "on", light_check=None
    )
    make_legacy(old)
    code, out = run(
        capsys,
        "--check",
        "--id",
        bed_refs.reference_id((DATA / "u1_z10_clear_ref.jpg").read_bytes()),
        "--confirm-empty",
        "I cleared the plate and looked",
        "--json",
    )
    [row] = json.loads(out)
    assert code == 0 and row["provenance_recorded"] is True and row["status"] == "unvalidated"
    assert (
        row["job_watch"]["usable"] is False and "unvalidated" in row["job_watch"]["why_not"]
    )  # never a fabricated LED check
    meta = json.loads(Path(old["path"]).with_suffix(".json").read_text())
    assert meta["provenance"] == {
        "empty_basis": "owner-assumed",
        "method": "check",
        "why": "I cleared the plate and looked",
    }
    assert (
        meta["light"] == "unknown"
        and meta["legacy_light"] == "on"
        and meta["light_check"]["verified_on"] is None
    )


def test_check_exits_1_and_says_why_when_a_picture_fails(
    capsys: pytest.CaptureFixture[str],
    xdg: Path,  # noqa: F811 — the imported pytest fixture, used as its parameter
) -> None:
    ref = seed(10.0, "u1_z10_clear_ref.jpg")
    cv2.imwrite(
        ref["path"], np.zeros((270, 480, 3), np.uint8)
    )  # the picture went black
    code, out = run(capsys, "--check", "--z", "10", "--json")
    [row] = json.loads(out)
    assert (
        code == 1
        and row["ok"] is False
        and any("too dark" in r for r in row["reasons"])
    )
    assert row["status"] == "invalid" and row["job_watch"]["usable"] is False


def test_check_with_confirm_empty_needs_a_named_reference_and_a_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed(10.0, "u1_z10_clear_ref.jpg")
    with pytest.raises(UsageError, match="pass --id or --z"):
        run(capsys, "--check", "--confirm-empty", "why")
    with pytest.raises(UsageError, match="needs the reason"):
        run(capsys, "--check", "--z", "10", "--confirm-empty", "  ")


# ---- reset ------------------------------------------------------------------------------------------


def three(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    refs = [
        seed(10.0, "u1_z10_clear_ref.jpg"),
        seed(70.0, "u1_z200_clear_ref_1016.jpg"),
        seed(200.0, "u1_z200_clear_ref.jpg"),
    ]
    capsys.readouterr()
    return refs


def test_reset_revokes_only_the_selected_reference_and_keeps_every_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refs = three(capsys)
    files = sorted(p.name for p in refs_dir("u1").glob("plate-*"))
    code, out = run(capsys, "--reset", "--z", "70", "--why", "blurred", "--json")
    res = json.loads(out)
    assert (
        code == 0
        and res["revoked"] == [refs[1]["id"]]
        and res["generation"] == 1
        and res["deleted"] is False
    )
    assert (
        sorted(p.name for p in refs_dir("u1").glob("plate-*")) == files
    )  # nothing moved or removed
    _, out = run(capsys, "--json")
    status = {r["z"]: r["status"] for r in json.loads(out)}
    assert status == {10.0: "valid", 70.0: "revoked", 200.0: "invalid"}
    assert res["still_usable"] and refs[1]["id"] not in res["still_usable"]


def test_after_a_reset_the_references_are_blind_and_the_idle_verdict_does_not_use_them(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refs = three(capsys)
    code, out = run(capsys, "--reset", "--all", "--why", "new plate")
    assert (
        code == 0
        and "BLIND" in out
        and "--capture --heights" in out
        and "generation is now 1" in out
    )
    dev = get_device("u1")
    from printer_ops.bed import bed_config

    assert (
        RS.select(
            dev, bed_config(dev), 10.0, (DATA / "u1_z10_clear_ref.jpg").read_bytes()
        ).__class__
        is RS.Refusal
    )  # type: ignore[attr-defined]
    assert B.RefStore("u1").load() == []  # revoked: not judged against at all
    img = B.decode_small((DATA / "u1_z10_clear_ref.jpg").read_bytes())
    v = B.classify(img, B.RefStore("u1").load(), 10.0, "u1")
    assert v.bed == "unknown" and "no empty-bed reference" in v.reason
    assert all(
        Path(r["path"]).is_file() for r in refs
    )  # the files are still there, listed as revoked


def test_reset_needs_exactly_one_scope_and_delete_needs_yes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    three(capsys)
    for argv in (
        ["--reset"],
        ["--reset", "--all", "--z", "10"],
        ["--reset", "--id", "abcd", "--all"],
    ):
        with pytest.raises(UsageError, match="exactly one scope"):
            run(capsys, *argv)
    with pytest.raises(UsageError, match="--delete needs --yes"):
        run(capsys, "--reset", "--all", "--delete")
    with pytest.raises(UsageError, match="--yes goes with --delete"):
        run(capsys, "--reset", "--all", "--yes")
    with pytest.raises(InvalidArgument):
        run(capsys, "--reset", "--all", "--plate", "bad plate!")
    assert bed_refs.load_ledger("u1").generation == 0  # none of them reset anything


def test_reset_filters_by_plate_and_light_and_delete_archives(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refs = three(capsys)
    with pytest.raises(UsageError, match="nothing was reset"):
        run(capsys, "--reset", "--all", "--plate", "textured")
    with pytest.raises(UsageError, match="nothing was reset"):
        run(capsys, "--reset", "--z", "10", "--light", "off")
    code, out = run(
        capsys,
        "--reset",
        "--z",
        "10,200",
        "--light",
        "on",
        "--delete",
        "--yes",
        "--json",
    )
    res = json.loads(out)
    assert (
        code == 0
        and sorted(res["revoked"]) == sorted([refs[0]["id"], refs[2]["id"]])
        and res["deleted"] is True
    )
    assert (
        not (refs_dir("u1") / "plate-z10.0-on.json").exists()
        and (refs_dir("u1") / "plate-z70.0-on.json").exists()
    )
    archived = sorted((refs_dir("u1") / "archive").glob("*-plate-z10.0-on/*"))
    assert {p.name for p in archived} >= {
        "plate-z10.0-on.json",
        "plate-z10.0-on.jpg",
        "archived.json",
    }
    assert bed_refs.load_ledger("u1").generation == 1


# ---- flags --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--show", "--reset", "--all"], "contradict"),
        (["--show", "--check"], "contradict"),
        (["--show", "--capture"], "contradict"),
        (["--id", "abcd"], "does not take --id"),
        (["--yes"], "does not take --yes"),
        (["--sheet"], "does not take --sheet"),
        (["--show", "--why", "x"], "does not take --why"),
        (["--check", "--all"], "does not take --all"),
        (["--reset", "--all", "--confirm-empty", "x"], "does not take --confirm-empty"),
        (["--heights", "10,20"], "goes with --capture"),
        (["--capture", "--heights", "10", "--from", "x.jpg"], "contradict"),
        (["--capture", "--heights", "10", "--best-view"], "contradict"),
        (["--capture", "--heights", "10", "--z", "10"], "contradict"),
        (["--capture", "--z", "10,20"], "one Z"),
        (["--refresh", "--show"], "contradict"),
    ],
)
def test_mode_flags_are_exclusive_and_stray_flags_are_structured_errors(
    capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    with pytest.raises(UsageError, match=message):
        run(capsys, *argv)


@pytest.mark.parametrize(
    "heights", ["", "a,b", "10,10", "-5", "1,2,3,4,5,6,7,8,9,10,11,12,13", "10,nan"]
)
def test_heights_must_be_a_short_list_of_distinct_finite_zs(heights: str) -> None:
    with pytest.raises(InvalidArgument):
        H.parse_heights(heights)
    assert H.parse_heights("100,70") == [100.0, 70.0]


def test_other_subcommands_do_not_take_the_new_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for sub in ("check", "status"):
        with pytest.raises(UsageError, match="does not take --show"):
            B.main([sub, "u1", "--show"])


def test_help_documents_every_mode(capsys: pytest.CaptureFixture[str]) -> None:
    assert B.main(["--help"]) == 0
    text = capsys.readouterr().out
    for fragment in (
        "reference NAME --show",
        "reference NAME --check",
        "reference NAME --reset",
        "--capture --heights Z1,Z2",
        "--confirm-empty",
        "--delete --yes",
    ):
        assert fragment in text, fragment


# ---- the idle verdict never stands on an untrusted reference ----------------------------------------


def test_a_legacy_reference_never_makes_a_clear_bed_or_a_missing_plate() -> None:
    old = seed(10.0, "u1_z10_clear_ref.jpg")
    make_legacy(old)
    img = B.decode_small((DATA / "u1_z10_clear_ref.jpg").read_bytes())
    v = B.classify(img, B.RefStore("u1").load(), 10.0, "u1")
    assert (v.bed, v.plate) == ("unknown", "unknown")
    assert (
        "no trustworthy empty-bed reference" in v.reason and "unvalidated" in v.reason
    )
    assert "--capture --heights" in v.reason
    prov = v.info["provisional"]
    assert (
        prov["diagnostic_only"] is True and prov["bed"] == "clear"
    )  # what the pixels would say: a diagnostic, not a verdict
    assert v.info["reference"]["status"] == "unvalidated"


UNVERIFIED = {
    "found": True,
    "switched": True,
    "on_for_frame": True,
    "verified_on": None,
}


@pytest.mark.parametrize(
    ("kw", "word"),
    [
        ({"provenance": None}, "unvalidated"),  # nobody vouched the bed was empty
        (
            {"light_check": lambda: UNVERIFIED},
            "light must be read back ON",
        ),  # the light was commanded, never read on
    ],
)
def test_an_untrusted_reference_is_unknown_with_the_fix_command(
    kw: dict[str, Any], word: str
) -> None:
    seed(10.0, "u1_z10_clear_ref.jpg", **kw)
    img = B.decode_small((DATA / "u1_z10_clear_ref.jpg").read_bytes())
    v = B.classify(
        img, B.RefStore("u1").load(), 10.0, "u1", ctx=bed_refs.JudgeContext()
    )
    assert (v.bed, v.plate) == ("unknown", "unknown") and word in v.reason
    assert (
        "--capture --heights 10" in v.reason
        and v.info["provisional"]["diagnostic_only"] is True
    )


def test_a_stale_or_another_plates_reference_never_makes_a_clear_bed() -> None:
    ref = seed(10.0, "u1_z10_clear_ref.jpg")
    path = Path(ref["path"]).with_suffix(".json")
    meta = json.loads(path.read_text())
    meta["ts"] = time.time() - 90 * 86400
    path.write_text(json.dumps(meta))
    img = B.decode_small((DATA / "u1_z10_clear_ref.jpg").read_bytes())
    stale = B.classify(
        img,
        B.RefStore("u1").load(),
        10.0,
        "u1",
        ctx=bed_refs.JudgeContext(max_age_days=30.0),
    )
    assert stale.bed == "unknown" and "stale" in stale.reason
    other = B.classify(
        img,
        B.RefStore("u1").load(),
        10.0,
        "u1",
        ctx=bed_refs.JudgeContext(plate="textured"),
    )
    assert other.bed == "unknown" and "incompatible" in other.reason


def test_a_valid_reference_still_makes_a_clear_bed() -> None:
    seed(10.0, "u1_z10_clear_ref.jpg")
    img = B.decode_small((DATA / "u1_z10_clear_ref.jpg").read_bytes())
    v = B.classify(
        img, B.RefStore("u1").load(), 10.0, "u1", ctx=bed_refs.JudgeContext()
    )
    assert v.bed == "clear" and v.info["reference"]["status"] == "valid"


# ---- capture --heights (a fake Moonraker; nothing real is moved) ---------------------------------------------------


def trip(p: LightPrinter, heights: list[float]) -> dict[str, Any]:
    return H.capture_heights(
        device(),
        CFG,
        heights,
        confirm_empty="TEST: plate physically inspected clear",
        part_height=20.0,
        adapter=p,
        camera=p.camera(),
        sleep=lambda s: None,
        settle_s=0.0,
    )


def test_capture_heights_publishes_a_lit_validated_set_together_and_puts_everything_back() -> (
    None
):
    p = LightPrinter("complete", 200.0)
    res = trip(p, [50.0, 70.0])
    assert res["published"] is True and res["view"]["restored"] is True and p.z == 200.0
    assert [r["z_requested"] for r in res["heights"]] == [50.0, 70.0] and all(
        r["ok"] for r in res["heights"]
    )
    log = p.log
    assert (
        log[0] == "SET_PIN PIN=chamber_light VALUE=1"
        and log[-1] == "SET_PIN PIN=chamber_light VALUE=0"
    )
    assert (
        sum(1 for e in log if e.endswith("VALUE=1")) == 1
    )  # the light was switched on ONCE
    listed = {r["z"]: r for r in B.list_references("u1")}
    assert set(listed) == {70.0, 50.0}
    for z, r in listed.items():
        assert r["schema"] == 2 and r["light"] == "on" and r["batch"] == res["batch"]
        assert r["provenance"] == {
            "empty_basis": "owner-assumed",
            "method": "heights",
            "why": "TEST: plate physically inspected clear",
        }
        assert r["light_check"]["verified_on"] is True and r["validation"]["ok"] is True
        assert (
            r["z_detail"] == {"requested": z, "settled": z, "source": "printer-read"}
            and r["status"] == "valid"
        )
    assert set(bed_refs.load_ledger("u1").batches[res["batch"]]["ids"]) == {
        r["id"] for r in listed.values()
    }
    assert not list(refs_dir("u1").glob(".stage-*"))


def test_one_failing_height_publishes_nothing_and_says_which_and_why() -> None:
    p = LightPrinter("complete", 200.0)
    cam = p.camera()
    grabs: list[int] = []

    def second_height_loses_the_light() -> None:
        grabs.append(1)
        if abs(p.z - 70.0) < 0.1:
            p.hidden.add(
                PIN
            )  # the printer stops reporting its light: it can no longer be read as on

    cam.on_grab = second_height_loses_the_light
    res = H.capture_heights(
        device(),
        CFG,
        [50.0, 70.0],
        confirm_empty="TEST: plate physically inspected clear",
        part_height=20.0,
        adapter=p,
        camera=cam,
        sleep=lambda s: None,
        settle_s=0.0,
    )
    assert res["published"] is False and res["ids"] == [] and res["batch"] is None
    bad = [r for r in res["heights"] if not r["ok"]]
    assert [r["z_requested"] for r in bad] == [70.0] and any("light" in reason for reason in bad[0]["reasons"])
    assert "nothing was published" in res["refused"] and B.list_references("u1") == []
    assert not list(refs_dir("u1").glob("plate-*")) and not list(
        refs_dir("u1").glob(".stage-*")
    )
    assert p.z == 200.0 and res["view"]["restored"] is True


class StuckLight(LightPrinter):
    """A light macro that succeeds and does nothing."""

    def run_gcode(self, script: str, *, timeout: float = 120.0) -> None:
        super().run_gcode(script)
        self.lit = False


def test_a_light_that_was_only_commanded_never_makes_a_lit_reference() -> None:
    p = StuckLight("complete", 200.0)
    res = trip(p, [70.0])
    assert res["published"] is False and B.list_references("u1") == []
    assert (
        "light was not read as on" in res["heights"][0]["reasons"][0]
        or "light must be read back ON" in res["heights"][0]["reasons"][0]
    )
    assert res["light"]["switched"] is True and res["light"]["verified_on"] is False


@pytest.mark.parametrize(
    ("make", "word"),
    [
        (lambda: LightPrinter("printing", 150.0), "printing"),
        (lambda: LightPrinter("complete", 200.0, homed=""), "not homed"),
    ],
)
def test_capture_heights_needs_an_idle_homed_printer_and_moves_nothing_otherwise(
    make: Any, word: str
) -> None:
    p = make()
    with pytest.raises(UsageError, match=word):
        trip(p, [70.0])
    assert p.scripts == [] and p.z in (150.0, 200.0) and B.list_references("u1") == []


def test_capture_heights_needs_a_writable_printer_and_heights_the_camera_sees() -> None:
    p = LightPrinter("complete", 200.0)
    with pytest.raises(UsageError, match="no writes"):
        H.capture_heights(
            device(access="read-only"),
            CFG,
            [70.0],
            confirm_empty="TEST: plate physically inspected clear",
        part_height=20.0,
            adapter=p,
            camera=p.camera(),
            sleep=lambda s: None,
            settle_s=0.0,
        )
    with pytest.raises(UsageError, match="cannot see the plate"):
        trip(p, [275.0])
    assert p.scripts == [] and p.log == []


def test_heights_that_stand_for_each_other_are_refused_before_anything_is_published() -> (
    None
):
    p = LightPrinter("complete", 200.0)
    res = trip(p, [70.0, 70.1])
    assert (
        res["published"] is False
        and "look the same" in res["refused"]
        and B.list_references("u1") == []
    )


def test_a_new_capture_archives_the_reference_it_replaces(
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = seed(70.0, "u1_z10_clear_ref.jpg")
    res = trip(LightPrinter("complete", 200.0), [70.0])
    assert res["published"] is True
    archived = list(
        (refs_dir("u1") / "archive").glob("*-plate-z70.0-on/plate-z70.0-on.json")
    )
    assert (
        len(archived) == 1 and json.loads(archived[0].read_text())["id"] == first["id"]
    )
    assert (refs_dir("u1") / "plate-z70.0-on.json").is_file()
