"""The job watch compares only against validated references and relearns when they change (issue #789).

CameraCheck -> JobWatch -> JobJudge with the real pixel tool in-process (numpy + OpenCV), synthetic frames built on the
bundled U1 calibration (and the K1 SE watch.bed.roi for the uncalibrated case) and the real store of references in a
temporary data dir. No printer, camera or network. What is proved:

- the first job frame is NEVER a baseline: with no valid lit reference every reading is blind, with the fix command;
  a legacy, unvalidated, stale or revoked reference is no reference;
- a part that left is `gone` against a valid reference; after a reset the old footprint, track and votes are archived and
  the judge starts over, so a NEW reference cannot be compared with the old mask or finish the old vote (no false
  `part_gone`), while the printer's own signals keep working through the relearning;
- a frame identical to the previous reading's is a stuck stream: blind.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")
import bed_part  # noqa: E402
import bed_refs  # noqa: E402
import bed_state as B  # noqa: E402
from bed_ref_fixtures import block, jpeg, paste, plate_frame, u1_device  # noqa: E402
from printer_ops import jobwatch as J  # noqa: E402
from printer_ops import jobwatch_run as R  # noqa: E402
from printer_ops.base import PRINTING  # noqa: E402
from printer_ops.bed import bed_config  # noqa: E402
from printer_ops.devices import get_device  # noqa: E402

DEVICES = """u1:
  adapter: moonraker
  host: 127.0.0.1
  port: 1
  model: Snapmaker U1
  watch:
    vision: {snapshot: "http://127.0.0.1:1/?action=snapshot"}
    bed: {enabled: true}
k1se:
  adapter: moonraker
  host: 127.0.0.1
  port: 1
  model: Creality K1 SE
  watch:
    vision: {snapshot: "http://127.0.0.1:1/?action=snapshot"}
    bed:
      enabled: true
      roi: [[0.31, 0.48], [0.72, 0.27], [0.92, 0.55], [0.92, 0.97], [0.41, 0.97]]
"""
DATA = Path(__file__).parent / "data" / "jobwatch"
LIT = {"found": True, "switched": True, "on_for_frame": True, "verified_on": True}
COMMANDED = {
    "found": True,
    "switched": True,
    "on_for_frame": True,
    "verified_on": None,
}  # a command, never read back
JOB_Z = 12.0


@pytest.fixture(autouse=True)
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var, sub in (
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CACHE_HOME", "cache"),
    ):
        monkeypatch.setenv(var, str(tmp_path / sub))
    cfg = tmp_path / "config" / "3d-cli"
    cfg.mkdir(parents=True)
    (cfg / "printer-devices.yaml").write_text(DEVICES, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def tool(argv: list[str]) -> dict[str, Any]:
    return bed_part.run_check(bed_part.build_parser().parse_args(argv))


def store(
    name: str,
    jpg: bytes,
    z: float,
    *,
    light: bool = True,
    provenance: bool = True,
    **kw: Any,
) -> dict[str, Any]:
    dev = get_device(name)
    return B.capture_reference(
        dev,
        bed_config(dev),
        plate=True,
        frame=jpg,
        frame_z=z,
        now=kw.pop("now", time.time()),
        light_check=(lambda: LIT) if light else (lambda: COMMANDED),
        provenance=bed_refs.provenance("operator-capture", "from-file")
        if provenance
        else None,
        **kw,
    )


class Source:
    def __init__(self) -> None:
        self.frame = b""
        self.n = 0

    def grab(self) -> bytes:
        return self.frame

    def noodles(self) -> list[tuple[str, float]]:
        return []

    def show(self, jpg: bytes) -> None:
        """A live camera never sends the same bytes twice: a trailing comment, which no decoder reads."""
        self.n += 1
        self.frame = jpg + f"\n#{self.n}".encode()


class Responder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[J.Finding]]] = []

    def respond(self, action: str, findings: list[J.Finding], **_: Any) -> None:
        self.calls.append((action, findings))


def watcher(
    name: str, tmp_path: Path
) -> tuple[R.JobWatch, Source, Responder, list[str]]:
    run_dir = tmp_path / "state" / "3d-cli" / "jobwatch" / name
    said: list[str] = []
    cfg = J.JobConfig()
    source, responder = Source(), Responder()
    watch = R.JobWatch(
        source,
        R.CameraCheck(name, run_dir, tool, cfg),
        responder,  # type: ignore[arg-type]
        cfg,
        R.CheckpointTracker((), None),
        clock=lambda: 0.0,
        sleep=lambda s: None,
        echo=said.append,
    )
    return watch, source, responder, said


def look(
    watch: R.JobWatch,
    source: Source,
    jpg: bytes,
    n: int,
    z: float = JOB_Z,
    layer: int = 5,
) -> J.Verdict:
    source.show(jpg)
    o = J.Observation(
        float(n * 60), PRINTING, layer=layer, total_layer=100, progress=layer / 100, z=z
    )
    return watch.check(o, float(n * 60))


class Plate:
    """Synthetic frames of the U1 plate at the job's Z: empty, and with a part standing on it."""

    def __init__(self) -> None:
        self.dev = u1_device()
        self.empty = plate_frame(self.dev, JOB_Z, level=110, seed=3)
        self.part = block(self.dev, JOB_Z, 0.15)
        self.standing = paste(self.empty, self.part, (220, 60, 60))
        self.ref10 = jpeg(plate_frame(self.dev, 10.0, level=110, seed=3))


# ---- no baseline from the job ------------------------------------------------------------------------


def test_without_a_valid_lit_reference_every_reading_is_blind_with_the_fix_command(
    tmp_path: Path,
) -> None:
    p = Plate()
    watch, source, _, said = watcher("u1", tmp_path)
    for n in range(4):
        v = look(watch, source, jpeg(p.standing), n)
        assert v.label == J.BLIND and v.findings == []
    reason = watch.history[-1]["numbers"]["reason"]
    assert (
        "no valid lit reference" in reason
        and "3d printer bed reference u1 --capture --heights 12" in reason
    )
    assert (
        not (watch.camera.dir / "baseline.jpg").exists()
        and watch.camera.reference is None
    )


@pytest.mark.parametrize(
    ("kw", "word"),
    [
        ({"provenance": False}, "unvalidated"),  # nobody vouched the bed was empty
        ({"light": False}, "unlit"),  # a light that was never read on
        ({"now": time.time() - 90 * 86400}, "stale"),
    ],
)
def test_a_reference_that_is_not_valid_and_lit_is_no_baseline(
    tmp_path: Path, kw: dict[str, Any], word: str
) -> None:
    p = Plate()
    store("u1", p.ref10, 10.0, **kw)
    watch, source, _, _ = watcher("u1", tmp_path)
    v = look(watch, source, jpeg(p.standing), 0)
    assert v.label == J.BLIND
    reason = watch.history[-1]["numbers"]["reason"]
    assert word in reason and "no valid lit reference" in reason


def test_a_legacy_record_is_never_a_baseline(tmp_path: Path) -> None:
    p = Plate()
    legacy = store("u1", p.ref10, 10.0)
    meta_path = Path(legacy["path"]).with_suffix(".json")
    meta = json.loads(meta_path.read_text())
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
    ):
        meta.pop(k, None)
    meta_path.write_text(json.dumps(meta))
    watch, source, _, _ = watcher("u1", tmp_path)
    assert look(watch, source, jpeg(p.standing), 0).label == J.BLIND
    assert "unvalidated" in watch.history[-1]["numbers"]["reason"]


def test_a_stuck_stream_is_blind(tmp_path: Path) -> None:
    p = Plate()
    store("u1", p.ref10, 10.0)
    watch, source, _, _ = watcher("u1", tmp_path)
    look(watch, source, jpeg(p.standing), 0)
    source.n = 0
    again = watch.camera.reading(
        source.frame, J.Observation(1.0, PRINTING, layer=5, z=JOB_Z)
    )  # the very same bytes
    assert again.status == "blind" and "identical" in again.numbers["reason"]


# ---- a valid reference: the receipt, the vote and the reset -----------------------------------------------


def arm(watch: R.JobWatch, source: Source, p: Plate) -> int:
    n = 0
    for _ in range(3):  # layer >= arm_layer, two readings that show the part
        v = look(watch, source, jpeg(p.standing), n)
        n += 1
    assert watch.judge.armed, v.label
    return n


def test_a_valid_reference_is_compared_with_its_receipt_and_the_run_keeps_a_copy(
    tmp_path: Path,
) -> None:
    p = Plate()
    ref = store("u1", p.ref10, 10.0)
    watch, source, _, _ = watcher("u1", tmp_path)
    arm(watch, source, p)
    nums = watch.history[-1]["numbers"]
    receipt = nums["reference"]
    assert (
        receipt["id"] == ref["id"]
        and receipt["image"] == ref["path"]
        and receipt["light_verified"] is True
    )
    assert (
        receipt["generation"] == 0
        and receipt["coverage"] > 0.9
        and nums["baseline_image"] == ref["path"]
    )
    assert len(nums["frame_sha256"]) == 64
    cached = json.loads((watch.camera.dir / "baseline.json").read_text())
    assert (
        cached["id"] == ref["id"]
        and (watch.camera.dir / "baseline.jpg").read_bytes()
        == Path(ref["path"]).read_bytes()
    )


def test_a_part_that_left_is_gone_against_a_valid_reference_after_two_readings(
    tmp_path: Path,
) -> None:
    p = Plate()
    store("u1", p.ref10, 10.0)
    watch, source, _, _ = watcher("u1", tmp_path)
    n = arm(watch, source, p)
    assert (
        look(watch, source, jpeg(p.empty), n).findings == []
    )  # one vote is not a finding
    v = look(watch, source, jpeg(p.empty), n + 1)
    assert [f.kind for f in v.findings] == [J.PART_GONE]


def test_a_reset_archives_the_old_state_and_the_old_votes_cannot_finish_a_false_part_gone(
    tmp_path: Path,
) -> None:
    """valid reference -> one gone vote -> reset -> a new valid reference: the footprint, the track and the vote made
    against the old one are archived (not reused, not erased) and the judge starts over."""
    p = Plate()
    old = store("u1", p.ref10, 10.0)
    watch, source, responder, said = watcher("u1", tmp_path)
    n = arm(watch, source, p)
    assert look(watch, source, jpeg(p.empty), n).label == J.GONE  # vote 1 of 2
    run_dir = watch.camera.dir
    assert (run_dir / "footprint.png").is_file() and (run_dir / "track.json").is_file()
    dev = get_device("u1")
    bed_refs.reset_references(
        "u1", ids=[old["id"]], scope={"all": True}, why="blurred", now=time.time()
    )
    new = store(
        "u1",
        jpeg(plate_frame(p.dev, 10.0, level=110, seed=3)) + b"\n#second take",
        10.0,
    )
    assert new["id"] != old["id"] and bed_config(dev) is not None
    v = look(
        watch, source, jpeg(p.empty), n + 1
    )  # the second empty frame: with the old vote it would finish part_gone
    assert (
        v.findings == []
        and not watch.judge.armed
        and watch.judge.labels.count(J.GONE) == 0
    )
    assert any("camera relearns" in s for s in said)
    archive = sorted(run_dir.glob("archive-*"))
    assert len(archive) == 1 and {f.name for f in archive[0].iterdir()} >= {
        "footprint.png",
        "track.json",
        "baseline.json",
    }
    assert json.loads((archive[0] / "baseline.json").read_text())["id"] == old["id"]
    assert (
        watch.camera.reference is None
    )  # fail closed: this reading was blind, the next one selects the new one
    assert not (run_dir / "footprint.png").exists()  # the old mask is not in use
    assert responder.calls == []
    # the relearned run works again: the part is seen, armed, and gone is found again from the NEW reference
    for k in range(3):
        look(watch, source, jpeg(p.standing), n + 2 + k)
    assert (
        watch.judge.armed
        and watch.camera.reference is not None
        and watch.camera.reference["id"] == new["id"]
    )
    look(watch, source, jpeg(p.empty), n + 5)
    assert [f.kind for f in look(watch, source, jpeg(p.empty), n + 6).findings] == [
        J.PART_GONE
    ]


def test_when_every_reference_is_reset_the_run_is_blind_not_gone_and_signals_stay_active(
    tmp_path: Path,
) -> None:
    p = Plate()
    old = store("u1", p.ref10, 10.0)
    watch, source, _, _ = watcher("u1", tmp_path)
    n = arm(watch, source, p)
    bed_refs.reset_references(
        "u1", ids=[old["id"]], scope={"all": True}, why="", now=time.time()
    )
    v = look(watch, source, jpeg(p.empty), n)
    assert v.label == J.BLIND and v.findings == [] and not watch.judge.armed
    assert watch.history[-1]["numbers"]["reference_dropped"] == old["id"]
    assert not (watch.camera.dir / "baseline.jpg").exists()
    # the printer's own signals still judge a reading while the camera relearns
    o = J.Observation(
        999.0, PRINTING, layer=6, z=JOB_Z, noodles=[("noodle", 0.99)], events=[]
    )
    source.show(jpeg(p.empty))
    watch.source.noodles = lambda: [("noodle", 0.99)]  # type: ignore[method-assign]
    v2 = watch.check(o, 999.0)
    assert [f.kind for f in v2.findings] == [J.NOODLE]


def test_a_new_ledger_generation_relearns_even_when_the_reference_is_still_valid(
    tmp_path: Path,
) -> None:
    p = Plate()
    keep = store("u1", p.ref10, 10.0)
    other = store("u1", jpeg(plate_frame(p.dev, 100.0, level=110, seed=5)), 100.0)
    watch, source, _, said = watcher("u1", tmp_path)
    n = arm(watch, source, p)
    bed_refs.reset_references(
        "u1", ids=[other["id"]], scope={"z": 100.0}, why="x", now=time.time()
    )
    v = look(watch, source, jpeg(p.standing), n)
    assert not watch.judge.armed and any("camera relearns" in s for s in said)
    assert (
        watch.camera.reference is not None
        and watch.camera.reference["id"] == keep["id"]
    )
    assert watch.camera.reference["generation"] == 1 and v.findings == []


def test_a_reference_bank_switch_on_a_calibrated_camera_keeps_the_footprint(
    tmp_path: Path,
) -> None:
    """The footprint lives in camera coordinates with the Z it was learnt at: another reference of the bank (another Z)
    is a re-projection, not a relearn (the job's Z moves through the bank all the time)."""
    p = Plate()
    first = store("u1", p.ref10, 10.0)
    watch, source, _, said = watcher("u1", tmp_path)
    n = arm(watch, source, p)
    far = store("u1", jpeg(plate_frame(p.dev, 60.0, level=110, seed=3)), 60.0)
    assert far["id"] != first["id"]
    v = look(
        watch,
        source,
        jpeg(
            paste(
                plate_frame(p.dev, 60.0, level=110, seed=3),
                block(p.dev, 60.0, 0.15),
                (220, 60, 60),
            )
        ),
        n,
        z=60.0,
    )
    assert watch.judge.armed and not any("relearns" in s for s in said), v.label


# ---- the uncalibrated camera (watch.bed.roi): the plate is followed from the baseline ---------------------------------------


def k1_frame(name: str, n: int) -> bytes:
    return (DATA / name).read_bytes() + f"\n#{n}".encode()


def k1_arm(watch: R.JobWatch, source: Source) -> int:
    n = 0
    for _ in range(3):
        source.show((DATA / "part.jpg").read_bytes())
        o = J.Observation(
            float(n * 60),
            PRINTING,
            layer=5,
            total_layer=100,
            progress=0.05,
            z=0.2 + 0.1,
        )
        watch.check(o, float(n * 60))
        n += 1
    assert watch.judge.armed
    return n


def k1_look(watch: R.JobWatch, source: Source, name: str, n: int) -> J.Verdict:
    source.show((DATA / name).read_bytes())
    return watch.check(
        J.Observation(
            float(n * 60), PRINTING, layer=6, total_layer=100, progress=0.06, z=0.3
        ),
        float(n * 60),
    )


def test_an_affine_bank_switch_archives_the_track_and_the_footprint_and_relearns(
    tmp_path: Path,
) -> None:
    empty = (DATA / "empty.jpg").read_bytes()
    old = store("k1se", empty, 0.2)
    watch, source, _, said = watcher("k1se", tmp_path)
    n = k1_arm(watch, source)
    assert k1_look(watch, source, "empty.jpg", n).label == J.GONE  # one vote
    run_dir = watch.camera.dir
    assert (run_dir / "track.json").is_file() and "warp" in json.loads(
        (run_dir / "track.json").read_text()
    )
    bed_refs.reset_references(
        "k1se", ids=[old["id"]], scope={"all": True}, why="new plate", now=time.time()
    )
    new = store("k1se", empty + b"\n#another take", 0.2)
    v = k1_look(watch, source, "empty.jpg", n + 1)
    assert (
        v.findings == []
        and not watch.judge.armed
        and watch.judge.labels.count(J.GONE) == 0
    )
    assert any("camera relearns" in s for s in said)
    [archive] = sorted(run_dir.glob("archive-*"))
    assert {f.name for f in archive.iterdir()} >= {"footprint.png", "track.json"}
    assert not (run_dir / "track.json").exists() or watch.camera.reference is not None
    nxt = k1_look(watch, source, "empty.jpg", n + 2)
    assert (
        nxt.findings == []
        and watch.camera.reference is not None
        and watch.camera.reference["id"] == new["id"]
    )
