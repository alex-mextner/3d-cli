"""Validated references (issue #789): the record, its status and the ledger (lib/bed_refs.py, stdlib only).

A reference is `valid` only with a passing validation of its picture AND honest empty-bed provenance; brightness or
metadata never prove the bed was empty. A reset revokes only the selected references, bumps the ledger generation and
keeps every file. Nothing here touches a printer, a camera or the network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import bed_refs as R

NOW = 1_800_000_000.0
DAY = 86400.0
JPEG = b"\xff\xd8 a picture \xff\xd9"
LIT = {"found": True, "switched": True, "on_for_frame": True, "verified_on": True}


@pytest.fixture(autouse=True)
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var, sub in (
        ("XDG_STATE_HOME", "state"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CACHE_HOME", "cache"),
    ):
        monkeypatch.setenv(var, str(tmp_path / sub))
    return tmp_path


def record(**over: Any) -> dict[str, Any]:
    """A schema-2 record of printer u1 as a capture writes it (a valid one unless `over` breaks it)."""
    light, check = R.light_for_record(LIT, True)
    meta = {
        "kind": "plate",
        "z": 10.0,
        "ts": NOW - DAY,
        "plate": "default",
        "light": light,
        **R.build_record(
            printer="u1",
            printer_model="Snapmaker U1",
            camera={
                "fingerprint": "cal:abc",
                "calibration": "bundled",
                "image_width": 1920,
                "image_height": 1080,
            },
            jpeg=JPEG,
            z_requested=10.0,
            z_settled=10.0,
            z_source="printer-read",
            light_check=check,
            provenance=R.provenance("operator-capture", "capture", why="TEST: empty plate inspected"),
            validation=R.validation_record(True, [], {"luma_p50": 120.0, "plate_view": 0.98, "occlusion_checked": True}, NOW - DAY),
            generation=0,
            batch=None,
            now=NOW - DAY,
        ),
    }
    from reference_conditions_fixtures import proof

    meta["capture_conditions"] = proof(JPEG, 10, NOW - DAY)
    meta.update(over)
    return meta


def live(**over: Any) -> R.LiveIdentity:
    kw: dict[str, Any] = {
        "printer": "u1",
        "plate": "default",
        "camera_fingerprint": "cal:abc",
        "image_size": (1920, 1080),
        "max_age_days": 30.0,
        "now": NOW,
    }
    kw.update(over)
    return R.LiveIdentity(**kw)


def status(
    meta: dict[str, Any], ledger: R.Ledger | None = None, **over: Any
) -> R.Assessment:
    return R.assess(meta, ledger or R.Ledger("u1"), live(**over))


# ---- status -----------------------------------------------------------------------------------------


def test_a_validated_record_with_provenance_in_a_verified_light_is_valid_and_usable() -> (
    None
):
    a = status(record())
    assert a.status == R.VALID and a.reasons == () and R.usable_for_comparison(a)
    assert R.job_usable(record(), a)


def test_a_legacy_record_is_unvalidated_never_valid_whatever_its_pixels() -> None:
    legacy = {
        "kind": "plate",
        "z": 10.0,
        "ts": NOW - DAY,
        "plate": "default",
        "light": "on",
        "width": 480,
        "height": 270,
    }
    a = status(legacy)
    assert a.status == R.UNVALIDATED and not R.usable_for_comparison(a)
    assert "legacy" in a.reasons[0] and "--confirm-empty" in a.reasons[0]


def test_a_record_without_provenance_is_unvalidated_brightness_does_not_prove_empty() -> (
    None
):
    meta = record()
    del meta["provenance"]
    a = status(meta)
    assert a.status == R.UNVALIDATED and "provenance" in " ".join(a.reasons)
    owner = record(
        provenance={"empty_basis": "owner-assumed", "method": "check"}
    )  # the owner gave no reason
    assert status(owner).status == R.UNVALIDATED
    nonsense = record(provenance={"empty_basis": "looks-bright", "method": "x"})
    assert status(nonsense).status == R.UNVALIDATED


def test_a_failed_validation_is_invalid_and_lists_why() -> None:
    meta = record(
        validation=R.validation_record(
            False, ["too dark", "plate not visible"], {}, NOW
        )
    )
    a = status(meta)
    assert a.status == R.INVALID and a.reasons[:2] == ("too dark", "plate not visible")


def test_a_record_with_no_validation_block_is_unvalidated() -> None:
    meta = record()
    del meta["validation"]
    assert status(meta).status == R.UNVALIDATED


def test_old_records_are_stale_and_the_status_names_the_age() -> None:
    a = status(record(ts=NOW - 40 * DAY))
    assert a.status == R.STALE and "40 days" in a.reasons[0]
    assert status(record(ts=NOW - 40 * DAY), max_age_days=None).status == R.VALID


@pytest.mark.parametrize(
    ("over", "word"),
    [
        ({"printer": "k1se"}, "printer"),
        ({"plate": "textured"}, "plate type"),
        (
            {
                "camera": {
                    "fingerprint": "cal:other",
                    "image_width": 1920,
                    "image_height": 1080,
                }
            },
            "camera",
        ),
        (
            {
                "camera": {
                    "fingerprint": "cal:abc",
                    "image_width": 1280,
                    "image_height": 720,
                }
            },
            "1280x720",
        ),
    ],
)
def test_another_printer_plate_camera_or_image_size_is_incompatible(
    over: dict[str, Any], word: str
) -> None:
    a = status(record(**over))
    assert a.status == R.INCOMPATIBLE and word in " ".join(a.reasons)


def test_a_light_that_was_only_commanded_is_recorded_unknown_and_never_job_usable() -> (
    None
):
    commanded = {
        "found": True,
        "switched": True,
        "on_for_frame": True,
        "verified_on": None,
    }
    light, check = R.light_for_record(commanded, True)
    assert (
        light == R.LIGHT_UNKNOWN
        and check["commanded"] is True
        and check["verified_on"] is None
    )
    meta = record(light=light, light_check=check)
    a = status(meta)
    assert a.status == R.UNVALIDATED and not R.job_usable(
        meta, a
    )  # valid picture, but not lit for the job watch
    read_off = {**LIT, "verified_on": False}
    assert R.light_for_record(read_off, True)[0] == R.LIGHT_UNKNOWN
    dark_picture = R.light_for_record(LIT, False)  # read on, but the picture is not lit
    assert dark_picture[0] == R.LIGHT_UNKNOWN and not R.light_verified(dark_picture[1])


def test_a_printer_without_a_light_may_use_a_picture_that_is_lit() -> None:
    skipped = {"found": False, "skipped": "off by config", "on_for_frame": None}
    light, check = R.light_for_record(skipped, True)
    assert R.light_verified(check) and light == R.LIGHT_UNKNOWN


def test_provenance_needs_a_known_basis_and_the_owners_reason() -> None:
    with pytest.raises(ValueError):
        R.provenance("brightness", "capture")
    with pytest.raises(ValueError):
        R.provenance("owner-assumed", "check", why="  ")
    p = R.provenance("owner-assumed", "check", why="I cleared it")
    assert p == {
        "empty_basis": "owner-assumed",
        "method": "check",
        "why": "I cleared it",
    }


# ---- the ledger -------------------------------------------------------------------------------------


def make_store(tmp_path: Path, n: int = 3) -> tuple[Path, list[dict[str, Any]]]:
    d = tmp_path / "refs"
    d.mkdir()
    metas = []
    for i in range(n):
        jpeg = JPEG + bytes([i])
        z = 10.0 * (i + 1)
        meta = record(
            z=z,
            **R.build_record(
                printer="u1",
                printer_model=None,
                camera={},
                jpeg=jpeg,
                z_requested=z,
                z_settled=z,
                z_source="printer-read",
                light_check=R.light_for_record(LIT, True)[1],
                provenance=R.provenance("operator-capture", "heights", why="TEST: empty plate inspected"),
                validation=R.validation_record(True, [], {"plate_view": 0.98, "occlusion_checked": True}, NOW),
                generation=0,
                batch="b1",
                now=NOW - DAY,
            ),
        )
        from reference_conditions_fixtures import proof

        meta["capture_conditions"] = proof(jpeg, z, NOW - DAY)
        stem = R.stem("plate", z)
        (d / f"{stem}.json").write_text(json.dumps(meta), encoding="utf-8")
        (d / f"{stem}.jpg").write_bytes(jpeg)
        (d / f"{stem}.surface.png").write_bytes(b"png")
        metas.append(meta)
    return d, metas


def test_a_missing_ledger_is_generation_zero_and_a_broken_one_is_an_error(
    tmp_path: Path,
) -> None:
    d, _ = make_store(tmp_path)
    assert R.load_ledger("u1", d) == R.Ledger("u1")
    (d / "ledger").mkdir()
    (d / "ledger" / "ledger.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(R.LedgerError):
        R.load_ledger("u1", d)


def test_a_reset_revokes_only_the_selected_ids_bumps_the_generation_and_keeps_every_file(
    tmp_path: Path,
) -> None:
    d, metas = make_store(tmp_path)
    before = sorted(p.name for p in d.iterdir())
    out = R.reset_references(
        "u1",
        ids=[metas[0]["id"]],
        scope={"z": [10.0]},
        why="blurred",
        now=NOW,
        refs_dir=d,
    )
    assert (
        out["generation"] == 1
        and out["revoked"] == [metas[0]["id"]]
        and out["archived"] == []
    )
    assert sorted(p.name for p in d.iterdir() if p.name != "ledger") == sorted(
        [n for n in before if n != "ledger"] + [".capture.lock"]
    )
    led = R.load_ledger("u1", d)
    assert led.generation == 1 and set(led.revoked) == {metas[0]["id"]}
    assert led.revoked[metas[0]["id"]]["why"] == "blurred" and led.resets[0][
        "scope"
    ] == {"z": [10.0]}
    live_now = live()
    assert R.assess(metas[0], led, live_now).status == R.REVOKED
    assert (
        R.assess(metas[1], led, live_now).status == R.VALID
    )  # the others are untouched
    again = R.reset_references(
        "u1",
        ids=[metas[0]["id"], metas[1]["id"]],
        scope={"all": True},
        why="",
        now=NOW + 1,
        refs_dir=d,
    )
    assert again["generation"] == 2 and again["already_revoked"] == [metas[0]["id"]]


def test_a_reset_is_journaled_and_a_reset_needs_ids(tmp_path: Path) -> None:
    d, metas = make_store(tmp_path, 1)
    with pytest.raises(ValueError):
        R.reset_references(
            "u1", ids=[], scope={"all": True}, why="", now=NOW, refs_dir=d
        )
    R.reset_references(
        "u1",
        ids=[metas[0]["id"]],
        scope={"id": metas[0]["id"]},
        why="test",
        now=NOW,
        refs_dir=d,
    )
    line = json.loads(R.journal_path("u1").read_text().splitlines()[-1])
    assert (
        line["mode"] == "reset" and line["why"] == "test" and "reset" in line["verdict"]
    )


def test_delete_moves_the_files_to_the_archive_and_never_unlinks(
    tmp_path: Path,
) -> None:
    d, metas = make_store(tmp_path, 2)
    out = R.reset_references(
        "u1",
        ids=[metas[1]["id"]],
        scope={"z": 20.0},
        why="gone",
        now=NOW,
        delete=True,
        refs_dir=d,
    )
    stem = R.stem("plate", 20.0)
    assert not (d / f"{stem}.json").exists() and len(out["archived"]) == 3
    kept = sorted((d / "archive").glob(f"*-{stem}/*"))
    assert {p.name for p in kept} == {
        f"{stem}.json",
        f"{stem}.jpg",
        f"{stem}.surface.png",
        "archived.json",
    }
    assert json.loads((kept[0].parent / "archived.json").read_text())["why"].startswith(
        "deleted"
    )
    assert (d / f"{R.stem('plate', 10.0)}.json").exists()


def test_archive_never_overwrites_an_earlier_archive_of_the_same_second(
    tmp_path: Path,
) -> None:
    d, _ = make_store(tmp_path, 1)
    stem = R.stem("plate", 10.0)
    first = R.archive_reference_files(d, stem, why="a", now=NOW)
    (d / f"{stem}.json").write_text("{}", encoding="utf-8")
    second = R.archive_reference_files(d, stem, why="b", now=NOW)
    assert (
        first
        and second
        and {p.parent for p in first}.isdisjoint({p.parent for p in second})
    )
    assert R.archive_reference_files(d, "plate-z999.0", why="none", now=NOW) == []


def test_a_multi_height_batch_is_recorded_in_the_ledger(tmp_path: Path) -> None:
    d, metas = make_store(tmp_path)
    R.record_batch("u1", "b1", [m["id"] for m in metas], NOW, d)
    led = R.load_ledger("u1", d)
    assert led.batches["b1"]["ids"] == [m["id"] for m in metas] and led.generation == 0


def test_reference_files_are_the_meta_files_only_not_the_ledger_or_the_archive(
    tmp_path: Path,
) -> None:
    d, metas = make_store(tmp_path)
    R.reset_references(
        "u1", ids=[metas[0]["id"]], scope={}, why="", now=NOW, delete=True, refs_dir=d
    )
    (d / "calibration.json").write_text("{}", encoding="utf-8")
    names = sorted(p.name for p in d.glob("*.json") if R.is_reference_file(p))
    assert names == [f"{R.stem('plate', 20.0)}.json", f"{R.stem('plate', 30.0)}.json"]
    assert sorted(m["id"] for m, _ in R.stored_records(d)) == sorted(
        [metas[1]["id"], metas[2]["id"]]
    )


def test_a_legacy_record_is_identified_by_its_picture_so_it_can_be_revoked(
    tmp_path: Path,
) -> None:
    d = tmp_path / "refs"
    d.mkdir()
    (d / "plate-z200.0.json").write_text(
        json.dumps({"kind": "plate", "z": 200.0, "ts": NOW}), encoding="utf-8"
    )
    (d / "plate-z200.0.jpg").write_bytes(JPEG)
    [(meta, jpg)] = R.stored_records(d)
    assert meta["id"] == R.reference_id(JPEG) and jpg.name == "plate-z200.0.jpg"
    R.reset_references(
        "u1", ids=[meta["id"]], scope={"all": True}, why="old", now=NOW, refs_dir=d
    )
    assert R.assess(meta, R.load_ledger("u1", d), live()).status == R.REVOKED


def test_the_picture_is_checked_against_its_recorded_hash() -> None:
    meta = record()
    assert R.picture_problem(meta, JPEG) is None
    assert "hash differs" in str(R.picture_problem(meta, JPEG + b"x"))


# ---- the receipt and the job watch note ---------------------------------------------------------------


def test_the_receipt_names_the_record_its_image_its_zs_light_and_generation() -> None:
    meta = record()
    a = status(meta)
    r = R.receipt(meta, a, path="/refs/plate-z10.0.jpg", coverage=0.9, observable=0.8)
    assert (
        r["id"] == meta["id"]
        and r["image"] == "/refs/plate-z10.0.jpg"
        and r["sha256"] == meta["image"]["sha256"]
    )
    assert (r["z_requested"], r["z_settled"], r["light"], r["light_verified"]) == (
        10.0,
        10.0,
        "on",
        True,
    )
    assert (r["generation"], r["coverage"], r["observable"]) == (0, 0.9, 0.8)
    assert (
        r["provenance"]["empty_basis"] == "operator-capture"
        and r["validation_ok"] is True
    )
    assert "light_warning" not in r
    unverified = record(
        light_check={"commanded": True, "verified_on": None, "image_lit": True}
    )
    assert "light_warning" in R.receipt(unverified, status(unverified), path="p")


def test_the_job_watch_note_names_the_references_or_says_blind_with_the_fix(
    tmp_path: Path,
) -> None:
    d, metas = make_store(tmp_path)
    ok = R.job_watch_note("u1", plate="default", max_age_days=30.0, now=NOW, refs_dir=d)
    assert "3 valid lit reference(s) at Z 10, 20, 30" in ok
    R.reset_references(
        "u1",
        ids=[m["id"] for m in metas],
        scope={"all": True},
        why="",
        now=NOW,
        refs_dir=d,
    )
    blind = R.job_watch_note(
        "u1", plate="default", max_age_days=30.0, now=NOW, refs_dir=d
    )
    assert (
        "BLIND" in blind
        and "3 revoked" in blind
        and "3d printer bed reference u1 --capture --heights" in blind
    )
    empty = R.job_watch_note("u1", refs_dir=tmp_path / "nothing")
    assert "BLIND" in empty and "none stored" in empty
