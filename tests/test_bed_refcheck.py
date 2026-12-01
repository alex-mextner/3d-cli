"""The comparison of a job frame with an empty-bed baseline (lib/bed_part.py) and the pixel validity of a
reference (lib/bed_refcheck.py), issue #789.

On 2026-11-30 the u1 job watch took a frame at Z 275 (where the camera sees 0 % of the plate) as the
"empty-plate baseline", warped it to Z 12 with BORDER_REPLICATE and read the made-up pixels as an empty plate:
overlap 0.2477 / 0.2284 under `gone_overlap` -> `part_gone` -> cancel, with the part standing on the plate.
These tests rebuild that geometry from the bundled U1 calibration with synthetic frames.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")
import bed_part  # noqa: E402  (needs numpy + OpenCV)
import bed_refcheck as RC  # noqa: E402
import bed_state as B  # noqa: E402
from bed_ref_fixtures import (  # noqa: E402
    H,
    W,
    camera,
    block,
    bed_cfg,
    jpeg,
    paste,
    plate_frame,
    roi_device,
    surface_at,
    u1_device,
)

BASE_Z, JOB_Z = 275.0, 12.0
DATA = Path(__file__).parent / "data"


def measure(
    dev: Any, frame: Any, base: Any, z: float, base_z: float, footprint: Any = None
) -> tuple[dict[str, Any], Any, Any]:
    """`bed_part.measure`; the second item is what a healthy reading saves: (changed mask, its `Track` pose).
    `footprint` is such a pair, or a bare mask taken as learnt at this reading's Z."""
    mask, track = (
        footprint
        if isinstance(footprint, tuple)
        else (footprint, None if footprint is None else bed_part.Track(z=z))
    )
    nums, changed, region = bed_part.measure(
        jpeg(frame),
        jpeg(base),
        device=dev,
        z=z,
        base_z=base_z,
        footprint=mask,
        track=track,
    )
    learnt = None if changed is None else (changed, bed_part.Track(z=nums["pose"]["z"]))
    return nums, learnt, region


# ---- the incident -------------------------------------------------------------------------------


def test_a_baseline_taken_where_the_plate_is_out_of_view_is_blind_never_ok_with_a_made_up_overlap() -> (
    None
):
    """The incident: nothing of the plate is in the baseline's frame at its Z. The old code filled the whole
    plate region with the replicated border of the baseline and answered `ok` with a footprint overlap of ~0
    (a pale part on a pale plate looks like the made-up pixels): `part_gone`. It must say `blind`."""
    dev = u1_device()
    base = plate_frame(
        dev, BASE_Z, level=200, noise=2.0
    )  # no plate in view: the machine only
    part = block(dev, JOB_Z)
    frame = plate_frame(
        dev, JOB_Z, level=200, noise=2.0
    )  # the part stands there, pale like the plate
    nums, changed, region = measure(dev, frame, base, JOB_Z, BASE_Z, part)
    assert nums["status"] == "blind", nums
    assert nums["coverage"] < 0.05
    assert "overlap" not in nums and changed is None and region is None
    assert (
        surface_at(dev, JOB_Z).sum() > 20000
    )  # the plate IS in the job frame: the baseline is what lacks it


def test_the_calibration_agrees_with_the_incident_geometry() -> None:
    cam = B.camera_model(u1_device(), bed_cfg(u1_device()))
    assert B.bed_in_view(cam, 275.0) == 0.0
    assert B.bed_in_view(cam, 12.0) > 0.95


# ---- the warp -----------------------------------------------------------------------------------


def test_warp_baseline_marks_real_pixels_and_never_replicates_the_border() -> None:
    dev = u1_device()
    cam = camera(dev)
    base = plate_frame(dev, 10.0, level=150)
    warped, valid = bed_part.warp_baseline(base, cam, 10.0, 12.0)
    surface = surface_at(dev, 12.0)
    assert (
        valid & surface
    ).sum() / surface.sum() > 0.95  # 2 mm of travel: the plate is all real pixels
    assert not valid[:3].any()  # the frame border is no baseline pixel
    # pixels out of the source are 0, not the replicated edge colour
    shifted, v2 = bed_part.warp_baseline(base, cam, 10.0, 60.0)
    assert (shifted[~v2].max(axis=-1) <= base.max()).all()
    assert shifted[:1].max() == 0 or not v2[:1].any()
    _, none = bed_part.warp_baseline(plate_frame(dev, BASE_Z), cam, BASE_Z, JOB_Z)
    assert not none.any()  # the plate was not in the baseline's frame: nothing is valid


def test_a_baseline_that_backs_too_little_of_the_plate_is_blind_with_the_number() -> (
    None
):
    dev = u1_device()
    base = plate_frame(dev, 200.0)  # 15 % of the plate in its frame
    frame = plate_frame(dev, 100.0)  # 77 % in the job frame
    nums, *_ = measure(dev, frame, base, 100.0, 200.0)
    assert nums["status"] == "blind" and nums["coverage"] < bed_part.MIN_BASE_COVERAGE
    assert "needs 60%" in nums["reason"] and "Z 200.0" in nums["reason"]


# ---- a valid baseline still reads present / gone / colour changes ------------------------------


def baseline_and_frames() -> tuple[Any, Any, Any, Any]:
    dev = u1_device()
    base = plate_frame(dev, 10.0, level=110, seed=3)
    part = block(dev, JOB_Z, 0.15)
    return dev, base, part, plate_frame(dev, JOB_Z, level=110, seed=3)


def test_a_part_that_stands_is_present_and_one_that_left_is_gone() -> None:
    dev, base, part, empty = baseline_and_frames()
    standing = paste(empty, part, (220, 60, 60))
    nums, changed, _ = measure(dev, standing, base, JOB_Z, 10.0)
    assert (
        nums["status"] == "ok" and nums["coverage"] > 0.95 and nums["changed_px"] > 1500
    )
    footprint = changed
    present, *_ = measure(dev, standing, base, JOB_Z, 10.0, footprint)
    assert present["status"] == "ok" and present["overlap"] > 0.8
    gone, *_ = measure(dev, empty, base, JOB_Z, 10.0, footprint)
    assert (
        gone["status"] == "ok" and gone["overlap"] < 0.15 and gone["observable"] > 0.9
    )


def test_a_colour_change_of_the_part_is_still_present_not_gone() -> None:
    """A toolchange / filament change prints the next layers in another colour: the footprint still differs
    from the empty plate."""
    dev, base, part, empty = baseline_and_frames()
    first, footprint, _ = measure(
        dev, paste(empty, part, (220, 60, 60)), base, JOB_Z, 10.0
    )
    blue, *_ = measure(
        dev, paste(empty, part, (60, 60, 230)), base, JOB_Z, 10.0, footprint
    )
    assert blue["status"] == "ok" and blue["overlap"] > 0.8, blue


def test_the_light_changing_while_the_part_stands_is_no_loss() -> None:
    dev, base, part, empty = baseline_and_frames()
    _, footprint, _ = measure(dev, paste(empty, part, (220, 60, 60)), base, JOB_Z, 10.0)
    dim = np.clip(
        paste(empty, part, (220, 60, 60)).astype(np.float32) * 0.7, 0, 255
    ).astype(np.uint8)
    nums, *_ = measure(dev, dim, base, JOB_Z, 10.0, footprint)
    assert nums["status"] == "ok" and nums["overlap"] > 0.8, nums


# ---- frames and baselines that cannot carry a change: uncertain, not gone ---------------------------


def test_a_white_part_on_a_clipped_white_plate_is_uncertain_not_gone() -> None:
    dev = u1_device()
    surface = surface_at(dev, JOB_Z)
    base = np.full((H, W, 3), 60, np.uint8)
    base[surface] = 255
    part = block(dev, JOB_Z, 0.15)
    frame = base.copy()  # the white part is invisible on the white plate
    nums, *_ = measure(dev, frame, base, JOB_Z, JOB_Z, part)
    assert nums["status"] == "blind", nums
    assert "could show a change" in nums["reason"] or "over-exposed" in nums["reason"]


def test_a_black_part_on_a_black_plate_is_uncertain_not_gone() -> None:
    dev = u1_device()
    surface = surface_at(dev, JOB_Z)
    base = np.full((H, W, 3), 60, np.uint8)
    base[surface] = 8
    part = block(dev, JOB_Z, 0.15)
    nums, *_ = measure(dev, base.copy(), base, JOB_Z, JOB_Z, part)
    assert nums["status"] == "blind", nums


def test_a_footprint_that_is_clipped_in_both_pictures_is_not_evidence_of_absence() -> (
    None
):
    """Most of the plate is fine, but the part's own footprint sits in a clipped glare in both frames."""
    dev = u1_device()
    base = plate_frame(dev, JOB_Z, level=120)
    part = block(dev, JOB_Z, 0.1)
    base[part] = 255
    nums, *_ = measure(dev, base.copy(), base, JOB_Z, JOB_Z, part)
    assert nums["status"] == "blind" and nums["observable"] < RC.MIN_OBSERVABLE


def test_an_over_exposed_or_black_job_frame_is_blind() -> None:
    dev = u1_device()
    base = plate_frame(dev, JOB_Z)
    white = np.full((H, W, 3), 255, np.uint8)
    black = np.zeros((H, W, 3), np.uint8)
    for frame, word in ((white, "over-exposed"), (black, "too dark")):
        nums, *_ = measure(dev, frame, base, JOB_Z, JOB_Z, block(dev, JOB_Z))
        assert nums["status"] == "blind" and word in nums["reason"], nums


def test_a_toolhead_close_to_the_lens_is_blind_never_gone() -> None:
    """A large smooth out-of-focus object covers a third of the view: nothing behind it is evidence."""
    dev = u1_device()
    base = plate_frame(dev, JOB_Z, level=110)
    frame = base.copy()
    cv2.rectangle(frame, (0, 0), (300, 200), (170, 170, 170), -1)
    frame = cv2.GaussianBlur(frame, (9, 9), 0)
    nums, *_ = measure(dev, frame, base, JOB_Z, JOB_Z, block(dev, JOB_Z))
    assert nums["status"] == "blind" and "smooth object" in nums["reason"], nums


def test_the_head_test_does_not_fire_on_a_plate_with_a_part() -> None:
    dev, base, part, empty = baseline_and_frames()
    assert RC.head_occluder(empty) is None
    assert RC.head_occluder(paste(empty, part, (220, 60, 60))) is None


# ---- the real fixtures of the repo --------------------------------------------------------------

JOBWATCH = DATA / "jobwatch"


def fixture_measure(
    frame: str, footprint: Any = None
) -> tuple[dict[str, Any], Any, Any]:
    dev = roi_device()
    return bed_part.measure(
        (JOBWATCH / frame).read_bytes(),
        (JOBWATCH / "empty.jpg").read_bytes(),
        device=dev,
        z=0.2,
        base_z=0.2,
        footprint=footprint,
    )


def test_the_good_part_and_the_real_failures_read_as_before_when_the_baseline_is_valid() -> (
    None
):
    nums, footprint, _ = fixture_measure("part.jpg")
    assert nums["status"] == "ok" and nums["changed"] > 0.01 and nums["coverage"] == 1.0
    present, *_ = fixture_measure("part_dark_room.jpg", footprint)
    assert present["overlap"] > 0.5, present
    gone, *_ = fixture_measure("empty.jpg", footprint)
    assert gone["status"] == "ok" and gone["overlap"] < 0.1
    partial, *_ = fixture_measure("partial.jpg", footprint)
    assert partial["status"] == "ok" and 0.1 < partial["overlap"] < 0.9, partial
    spaghetti, *_ = fixture_measure("spaghetti.jpg", footprint)
    assert spaghetti["status"] == "ok" and spaghetti["outside"] > 0.5, spaghetti


# ---- pixel validity of a reference ---------------------------------------------------------------


def fixture_validity(name: str, z: float, dev: Any = None) -> RC.Validity:
    dev = dev or u1_device()
    img = B.decode_small((DATA / "bed" / name).read_bytes())
    cfg = bed_cfg(dev)
    cam = B.camera_model(dev, cfg)
    _, surface, _ = B.build_masks(dev, cfg, z, img.shape[:2])
    return RC.frame_validity(
        img, surface, None if cam is None else B.bed_in_view(cam, z)
    )


@pytest.mark.parametrize(
    ("name", "z", "roi"),
    [
        ("u1_z10_clear_ref.jpg", 10.0, False),
        ("u1_z200_clear_ref.jpg", 200.0, False),
        ("u1_z200_clear_ref_1016.jpg", 200.0, False),
        ("k1_z125_clear_ref.jpg", 125.0, True),
        ("k1_z125_clear_later.jpg", 125.0, True),
    ],
)
def test_reference_visibility_is_checked_separately_from_brightness(
    name: str, z: float, roi: bool
) -> None:
    v = fixture_validity(name, z, roi_device() if roi else None)
    # Historical Z200 views show only 15%; an uncalibrated ROI cannot prove whole-plate visibility.
    assert v.ok == (z == 10.0 and not roi), v.reasons
    assert (
        v.metrics["luma_p50"] >= RC.MIN_MEDIAN_LUMA
        and v.metrics["clipped_share"] < 0.05
    )


def test_a_black_a_blown_out_and_a_plate_outside_the_view_frame_are_invalid() -> None:
    dev = u1_device()
    surface = surface_at(dev, 10.0)
    black = np.zeros((H, W, 3), np.uint8)
    blown = np.full((H, W, 3), 255, np.uint8)
    dark = RC.frame_validity(black, surface, 0.98)
    bright = RC.frame_validity(blown, surface, 0.98)
    assert not dark.ok and "too dark" in dark.reasons[0]
    assert not bright.ok and "over-exposed" in bright.reasons[0]
    out = RC.frame_validity(plate_frame(dev, 275.0), surface_at(dev, 275.0), 0.0)
    assert (
        not out.ok and "not visible" in out.reasons[0] and out.metrics["plate_px"] == 0
    )


def test_the_decisive_frame_of_the_incident_is_a_head_occluder_if_the_private_file_is_present() -> (
    None
):
    """Read-only: the owner's private evidence is never copied into the repo; skipped where it is not there."""
    path = Path(
        "/home/ultra/xp/garage-band/projects/charging-shelf/print/runs/20261130T032611Z-u1-jobwatch/frame.raw.jpg"
    )
    if not path.is_file():
        pytest.skip("the private incident evidence is not on this machine")
    assert RC.head_occluder(B.decode_small(path.read_bytes())) is not None


# ---- traceability: frame hash, reference receipt, followed plate ------------------------------------


def test_every_reading_carries_the_frame_hash_and_the_reference_receipt_it_was_given() -> (
    None
):
    import hashlib

    dev, base, part, empty = baseline_and_frames()
    frame = jpeg(paste(empty, part, (220, 60, 60)))
    receipt = {"id": "abc123", "generation": 2, "sha256": "f" * 64, "z": 10.0}
    nums, *_ = bed_part.measure(
        frame, jpeg(base), device=dev, z=JOB_Z, base_z=10.0, reference=receipt
    )
    assert nums["status"] == "ok"
    assert {k: nums["reference"][k] for k in receipt} == receipt  # plus the coverage / observable this reading found
    assert nums["reference"]["coverage"] == nums["coverage"] and nums["reference"]["observable"] == nums["observable"]
    assert nums["frame_sha256"] == hashlib.sha256(frame).hexdigest()
    blind, *_ = bed_part.measure(
        frame, jpeg(base), device=dev, z=BASE_Z, base_z=10.0, reference=receipt
    )
    assert blind["status"] == "blind" and blind["frame_sha256"] == nums["frame_sha256"]
    plain, *_ = bed_part.measure(frame, jpeg(base), device=dev, z=JOB_Z, base_z=10.0)
    assert "reference" not in plain


def test_a_followed_plate_does_not_count_the_border_as_baseline() -> None:
    """The ROI path follows the plate with an affine warp; the pixels the shift uncovers are no baseline."""
    dev = roi_device()
    z = 0.2
    base = plate_frame(dev, z, level=120)
    shift = np.float32([[1, 0, 6], [0, 1, 0]])
    img = cv2.warpAffine(base, shift, (W, H), borderMode=cv2.BORDER_REFLECT)
    plate = (
        bed_part.plate_region(dev, bed_cfg(dev), z, (H, W)),
        bed_part.plate_surface(dev, bed_cfg(dev), z, (H, W)),
    )
    al = bed_part.follow_plate(base, img, plate, None, None)
    assert not isinstance(al, str), al
    assert not al.valid[:, :4].any()
    assert al.valid[H // 2, W // 2]


# ---- the footprint under a calibrated camera: carried with the bed's Z -----------------------------------

PLATE_PART_MM = (
    (95.0, 95.0),
    (145.0, 95.0),
    (145.0, 150.0),
    (95.0, 150.0),
)  # a flat part, mm on the plate


def plate_part_mask(dev: Any, z: float) -> Any:
    """The camera's projection (the bundled U1 calibration) of a part lying on the plate, with the bed at Z `z`."""
    cam = camera(dev)
    pts = np.array([[x, y, 0.0] for x, y in PLATE_PART_MM])
    px = (cam.project(pts, z) * (W / cam.width)).round().astype(np.int32)
    out = np.zeros((H, W), np.uint8)
    cv2.fillPoly(out, [px], 1)
    return out > 0


def iou(a: Any, b: Any) -> float:
    return float((a & b).sum()) / max(1, int((a | b).sum()))


@pytest.mark.parametrize("z", [30.0, 70.0, 100.0])
def test_a_stationary_part_keeps_its_footprint_when_the_bed_moves_in_z(
    z: float,
) -> None:
    """Review finding: the calibrated footprint used to be taken as it was whatever the Z (IoU 0.17 at Z 30, 0.0
    from Z 70): a part standing still read `overlap` ~0, i.e. gone. It is carried by the plate-plane homography."""
    dev = u1_device()
    learnt = plate_part_mask(dev, 10.0)
    expected = plate_part_mask(dev, z)
    assert (
        iou(learnt, expected) < 0.6
    )  # the uncarried mask would be wrong here: the test can fail
    carried = bed_part.carry_calibrated(learnt, bed_part.Track(z=10.0), camera(dev), z)
    assert not isinstance(carried, str), carried
    assert (
        iou(carried, expected) > 0.8
    )  # corners within 1 px; the rest is the raster edge of a ~40 px shape
    base = plate_frame(dev, z, level=110, seed=5)
    standing = paste(base, expected, (220, 60, 60))
    nums, *_ = measure(dev, standing, base, z, z, (learnt, bed_part.Track(z=10.0)))
    exact, *_ = measure(dev, standing, base, z, z, (expected, bed_part.Track(z=z)))
    assert nums["status"] == "ok" and nums["overlap"] > 0.5, (
        nums
    )  # gone_overlap is 0.25
    assert nums["overlap"] > 0.85 * exact["overlap"], (nums, exact)  # as if learnt here
    assert nums["footprint_pose_z"] == 10.0
    gone, *_ = measure(dev, base, base, z, z, (learnt, bed_part.Track(z=10.0)))
    assert gone["status"] == "ok" and gone["overlap"] < 0.15, gone


def test_a_footprint_without_a_usable_pose_is_blind_with_no_overlap_numbers() -> None:
    dev = u1_device()
    learnt = plate_part_mask(dev, 10.0)
    base = plate_frame(dev, 30.0, level=110, seed=5)
    standing = paste(base, plate_part_mask(dev, 30.0), (220, 60, 60))
    for track, word in (
        (None, "pose is unknown"),
        (bed_part.Track(bad="x.json: not json"), "not json"),
        (bed_part.Track(warp=np.eye(3, dtype=np.float32)[:2]), "pose is unknown"),
    ):
        nums, *_ = measure(dev, standing, base, 30.0, 30.0, (learnt, track))
        assert nums["status"] == "blind" and word in nums["reason"], nums
        assert "overlap" not in nums and "outside" not in nums


def test_a_footprint_that_leaves_the_view_is_blind_not_gone() -> None:
    dev = u1_device()
    cam = camera(dev)
    learnt = plate_part_mask(dev, 10.0)
    far = bed_part.carry_calibrated(learnt, bed_part.Track(z=10.0), cam, 275.0)
    assert isinstance(far, str) and "footprint" in far


def test_the_track_file_round_trips_and_a_malformed_one_is_flagged(
    tmp_path: Path,
) -> None:
    path = tmp_path / "t.json"
    bed_part.write_track(str(path), None, {"kind": "calibrated", "z": 12.5})
    assert bed_part.read_track(str(path)) == bed_part.Track(z=12.5)
    bed_part.write_track(str(path), [[1, 0, 2], [0, 1, 3]], None)
    track = bed_part.read_track(str(path))
    assert track is not None and track.warp is not None and track.warp[0, 2] == 2
    for bad in (
        '{"kind": "calibrated"}',
        '{"kind": "calibrated", "z": "x"}',
        "[1]",
        "nope",
    ):
        path.write_text(bad, encoding="utf-8")
        flagged = bed_part.read_track(str(path))
        assert flagged is not None and flagged.bad and flagged.z is None
    assert bed_part.read_track(str(tmp_path / "none.json")) is None
