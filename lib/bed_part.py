"""bed_part.py — is the printed part still on the plate? The pixel half of `3d printer watch NAME --job`.

Run through cli.pyrun with numpy + OpenCV (BED_DEPS) by printer_ops/jobwatch.py, once per check:

    bed_part.py check NAME --frame F.jpg --baseline B.jpg --baseline-z Z0 --z Z \
        [--footprint P.png] [--save-footprint P.png] [--annotated OUT.jpg] [--min-view 0.5] [--z-tol 2]

It measures; it does not decide. The decision (armed, present, gone, partial, growing) is the pure state
machine of jobwatch.py, so the pixel tool stays stateless: everything it needs lives in the files it is given.

WHAT IS MEASURED: the changed share of the plate region of `frame` against `baseline`, an image of the empty
  plate taken at the start of the job (`baseline-z` = the toolhead Z it was taken at). Same light/exposure
  robustness as the bed check (bed_state.difference: per-channel gain/offset fit, detrend, shift tolerance,
  opening). With a camera calibration the baseline is warped to the current Z (a homography of the bed plane:
  the bed moves in Z, the picture of the plate moves with it). With a `--footprint` (the changed mask the part
  had when the watcher last saw it healthy) it also says how much of that footprint is still changed
  (`overlap`) and how much changed OUTSIDE it (`outside`, relative to the footprint: spaghetti, a part that slid).

CHAINED BASELINE (a printer without a calibration, a `watch.bed.roi` polygon): nothing says how the bed's move
  shows in the picture, so the plate is FOLLOWED instead. Every healthy reading saves, next to the footprint,
  the affine transform (`--save-track`) that carries the baseline's plate onto that frame. The next reading
  starts from it (`--track`) and refines it with ECC (cv2.findTransformECC, correlation based: a global
  light change does not move it) on the plate pixels only, WITHOUT the part's footprint neighbourhood. Layer
  to layer the bed moves 0.2 mm (a px or less), so the chain never has to jump: 30 layers (6 mm) or 100 are
  the same small steps, and every step is anchored to the true empty baseline, so errors do not add up (the
  footprint is carried along by the change of transform). A part that vanishes then reads as `overlap` ~0:
  its footprint matches the empty plate again whatever Z it is at. Within `--z-tol` mm of the baseline a
  failed tracking falls back to the baseline as it is; beyond it the answer is `blind`.
  LIMITS: the plate must show texture (a blank plate cannot be followed: `blind`); the transform may not
  jump more than TRACK_STEP_PX between two readings (the camera was off, the bed went far while nothing was
  healthy: `blind`); a correlation under TRACK_MIN_CORR is `blind`. The model is affine, so the perspective
  of a big move is followed only approximately (the shift tolerance of the comparison absorbs a pixel or
  two). Spaghetti covering most of the plate may make the plate untrackable too: `blind`, never gone.

BLIND, NOT WRONG: when the plate is not in the frame at this Z (`view` under `--min-view`), when the baseline
  cannot be brought to this Z, or the frame is another size, the answer is `blind` with the reason and no
  numbers: a camera that cannot see must never read as "the part is gone".

INVARIANTS: read-only (files only; no printer, no network); numpy/OpenCV imported lazily; frames decode at
  bed_state.PROC_W (480 px).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

LIB = Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import bed_state as B  # noqa: E402
import bed_refcheck as RC  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Mapping

    import numpy as np

    from printer_ops.devices import Device
    from vision_geometry import CameraModel

MIN_VIEW = 0.5  # share of the plate that must be in the frame for the part to be judged
Z_TOL_MM = 2.0  # an uncalibrated baseline stands this far from its Z
ROI_GROW_PX = 9  # the plate region is grown by this many px of the 480-px frame: a part stands above it
FOOTPRINT_GROW_PX = 15  # changes this close to the footprint are the part itself growing, not new things
TRACK_STEP_PX = 12.0  # the plate may move this far (px of the 480-px frame) between two healthy readings
TRACK_MIN_CORR = 0.6  # ECC correlation of the baseline's plate with the frame's under which it is not followed
TRACK_MIN_PX = 4000  # plate pixels (outside the footprint) needed to follow it
TRACK_ERODE_PX = 7  # the plate edge is not trusted: the bed's border is where the static machine begins
MIN_BASE_COVERAGE = (
    0.6  # share of the plate (as the frame sees it) that real baseline pixels must back
)
FOOTPRINT_AREA_RATIO = (
    0.2,
    5.0,
)  # a carried footprint keeps between these multiples of its area, else the carrying is not trusted
MIN_OBSERVABLE = (
    RC.MIN_OBSERVABLE
)  # share of the footprint (plate) in which a change could have been seen
HOMOGRAPHY_NEAR_PX = 40  # plate points this close to a footprint (px of the 480-px frame) fit its homography


def blind(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "blind", "reason": reason, **extra}


def plate_homography(
    cam: CameraModel,
    z0: float,
    z1: float,
    scale: float,
    around: np.ndarray | None = None,
) -> np.ndarray:
    """The homography of the plate plane between the camera's view with the bed at Z `z0` and at Z `z1`, in a
    frame `scale` times the calibration's size (fitted on a grid of plate points; ValueError when it cannot be).
    `around`: a mask in the `z0` frame; the fit then uses only the plate points near it (the lens distortion
    makes a fit over the whole plate off by tens of px at one corner of it)."""
    import cv2
    import numpy as np

    pts = B._bed_points(cam, (0.0,), 9 if around is None else 41)
    a, b = cam.project(pts, z0) * scale, cam.project(pts, z1) * scale
    ok = np.isfinite(a).all(axis=1) & np.isfinite(b).all(axis=1)
    if around is not None and around.any():
        ys, xs = np.nonzero(around)
        m = HOMOGRAPHY_NEAR_PX
        ok &= (
            (a[:, 0] >= xs.min() - m)
            & (a[:, 0] <= xs.max() + m)
            & (a[:, 1] >= ys.min() - m)
            & (a[:, 1] <= ys.max() + m)
        )
    if int(ok.sum()) < 8:
        raise ValueError("the plate is behind the camera at one of the two Zs")
    h, _ = cv2.findHomography(a[ok].astype(np.float32), b[ok].astype(np.float32), 0)
    if h is None:
        raise ValueError("no homography between the two views of the plate")
    return np.asarray(h)


def warp_baseline(
    base: np.ndarray, cam: CameraModel, z0: float, z1: float
) -> tuple[np.ndarray, np.ndarray]:
    """(`base` as the camera would see it at Z `z1`, the mask of pixels that are REAL baseline pixels of the plate).

    `base` is the empty plate seen with the bed at Z `z0`; the bed plane moves between the two Zs, so the two
    views are related by a homography fitted on a grid of plate points. The scene off the plate (the machine) is
    not on that plane and does not follow; judge only the plate region.

    Out-of-source pixels are 0 (BORDER_CONSTANT), never a replicated border: a baseline that does not show the
    plate at `z0` (the camera sees 0 % of it at the U1's Z 275, issue #789) must not make up an empty plate.
    The valid mask is the baseline's own plate surface at `z0` (grown like the compared region) carried by the
    same homography, so it is empty when the plate was out of the baseline's frame."""
    import cv2
    import numpy as np
    from vision_geometry import bed_mask

    h = plate_homography(cam, z0, z1, base.shape[1] / cam.width)
    size = (base.shape[1], base.shape[0])
    warped = cv2.warpPerspective(
        base, h, size, borderMode=cv2.BORDER_CONSTANT, borderValue=0
    )
    in_bed = bed_mask(cam, z0, base.shape[:2]) > 0
    source = cv2.dilate(
        in_bed.astype(np.uint8), np.ones((2 * ROI_GROW_PX + 1,) * 2, np.uint8)
    )
    valid = (
        cv2.warpPerspective(
            source,
            h,
            size,
            flags=cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
        > 0
    )
    return warped, valid


def baseline_at(
    base: np.ndarray, base_z: float, z: float, cam: CameraModel | None, z_tol: float
) -> tuple[np.ndarray, np.ndarray] | str:
    """(the baseline as seen at Z `z`, the mask of its real pixels) or why it cannot be (a string)."""
    if abs(z - base_z) < 0.05:
        return base, all_real(base)
    if cam is None:
        if abs(z - base_z) <= z_tol:
            return base, all_real(base)
        return (
            f"the bed moved {abs(z - base_z):.1f} mm since the baseline (Z {base_z:.1f} -> {z:.1f}) and "
            "this printer has no camera calibration to warp it (a watch.bed.roi polygon only)"
        )
    try:
        return warp_baseline(base, cam, base_z, z)
    except ValueError as exc:
        return str(exc)


def all_real(base: np.ndarray) -> np.ndarray:
    import numpy as np

    return np.ones(base.shape[:2], bool)


def plate_region(
    device: Device, cfg: Any, z: float, shape: tuple[int, int]
) -> np.ndarray:
    """The plate surface at Z `z`, grown a little (a part stands on it), as the region to compare."""
    import cv2
    import numpy as np

    _, surface, _ = B.build_masks(device, cfg, z, shape)
    grown = (
        cv2.dilate(
            surface.astype(np.uint8), np.ones((2 * ROI_GROW_PX + 1,) * 2, np.uint8)
        )
        > 0
    )
    return grown


def plate_surface(
    device: Device, cfg: Any, z: float, shape: tuple[int, int]
) -> np.ndarray:
    """The plate surface at Z `z` as it is (not grown)."""
    _, surface, _ = B.build_masks(device, cfg, z, shape)
    return surface


# ---- following the plate (no camera calibration) ----------------------------------------------


def identity() -> np.ndarray:
    import numpy as np

    return np.eye(2, 3, dtype=np.float32)


def gray(img: np.ndarray) -> np.ndarray:
    import cv2
    import numpy as np

    return np.asarray(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), dtype=np.float32)


def move_mask(mask: np.ndarray, warp: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """`mask` carried by the affine `warp` (src -> dst) onto an image of `shape`."""
    import cv2
    import numpy as np

    moved = cv2.warpAffine(
        mask.astype(np.uint8),
        warp,
        (shape[1], shape[0]),
        flags=cv2.INTER_NEAREST,
    )
    return np.asarray(moved > 0)


def carry_footprint(
    footprint: np.ndarray, old: np.ndarray | None, new: np.ndarray | None
) -> np.ndarray:
    """The footprint seen under transform `old` (baseline -> the frame it was learnt on) as it is under `new`."""
    import cv2
    import numpy as np

    if new is None:
        return footprint
    inv = cv2.invertAffineTransform(identity() if old is None else old)
    step = (np.vstack([new, [0, 0, 1]]) @ np.vstack([inv, [0, 0, 1]]))[:2]
    return move_mask(footprint, step.astype(np.float32), footprint.shape)


def step_px(surface: np.ndarray, a: np.ndarray, b: np.ndarray) -> float:
    """How far transforms `a` and `b` put the corners of the plate's bounding box from each other (px)."""
    import cv2
    import numpy as np

    x, y, w, h = cv2.boundingRect(surface.astype(np.uint8))
    pts = np.array([[x, y, 1], [x + w, y, 1], [x, y + h, 1], [x + w, y + h, 1]]).T
    return float(np.abs(a @ pts - b @ pts).max())


def tracking_mask(
    surface: np.ndarray, start: np.ndarray, footprint: np.ndarray | None
) -> np.ndarray:
    """Where the plate is expected on the frame (under the transform it started from), minus its borders
    and the part: the pixels that say how the bed moved."""
    import cv2
    import numpy as np

    moved = move_mask(surface, start, surface.shape).astype(np.uint8)
    plate = cv2.erode(moved, np.ones((TRACK_ERODE_PX,) * 2, np.uint8))
    if footprint is not None and footprint.shape == surface.shape:
        grow = np.ones((2 * FOOTPRINT_GROW_PX + 1,) * 2, np.uint8)
        plate[cv2.dilate(footprint.astype(np.uint8), grow) > 0] = 0
    return plate


def ecc_fit(
    base: np.ndarray, img: np.ndarray, mask: np.ndarray, start: np.ndarray
) -> tuple[np.ndarray, float] | str:
    """The affine transform that carries `base` onto `img` on the masked pixels, refined from `start`."""
    import cv2

    stop = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 100, 1e-6)
    try:
        corr, warp = cv2.findTransformECC(
            gray(base), gray(img), start.copy(), cv2.MOTION_AFFINE, stop, mask, 5
        )
    except cv2.error:
        return "the plate's picture does not converge onto the baseline's (no texture, or it moved too far)"
    if corr < TRACK_MIN_CORR:
        return f"the plate matches the baseline's picture only to {corr:.2f} (under {TRACK_MIN_CORR})"
    return warp, float(corr)


def follow_plate(
    base: np.ndarray,
    img: np.ndarray,
    plate: tuple[np.ndarray, np.ndarray],
    footprint: np.ndarray | None,
    track: np.ndarray | None,
) -> Aligned | str:
    """The baseline carried onto the frame by following the plate, starting from the last healthy transform
    (`track`, else none), or why the plate cannot be followed."""
    _, surface = plate
    start = identity() if track is None else track
    mask = tracking_mask(surface, start, footprint)
    if int(mask.sum()) < TRACK_MIN_PX:
        return "too little of the plate is left in view to follow it"
    fit = ecc_fit(base, img, mask, start)
    if isinstance(fit, str):
        return fit
    warp, corr = fit
    moved = step_px(surface, start, warp)
    if moved > TRACK_STEP_PX:
        return f"it moved {moved:.0f} px since the last healthy reading (more than {TRACK_STEP_PX:.0f})"
    import cv2
    import numpy as np

    size = (base.shape[1], base.shape[0])
    shifted = cv2.warpAffine(
        base, warp, size, borderMode=cv2.BORDER_CONSTANT, borderValue=0
    )
    real = cv2.warpAffine(
        np.full(base.shape[:2], 255, np.uint8),
        warp,
        size,
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    # the plate as it moved, NOT grown: the grown band holds the static machine, which the baseline's move
    # would drag over and report as new material once the drift is more than a few px
    plate_now = move_mask(surface, warp, surface.shape)
    return Aligned(shifted, plate_now, plate_now, real > 0, warp, corr)


def tracking_numbers(al: Aligned, surface: np.ndarray) -> dict[str, Any]:
    """`warp` (to be saved) and, when the plate was followed, its correlation and drift since the baseline."""
    out: dict[str, Any] = {}
    if al.warp is None:
        return out
    out["warp"] = [[round(float(v), 5) for v in row] for row in al.warp]
    if al.corr is not None:
        out["track_corr"] = round(al.corr, 3)
        out["drift_px"] = round(step_px(surface, identity(), al.warp), 1)
    return out


@dataclass(frozen=True)
class Track:
    """What was saved with a footprint (`--save-track`): without a camera calibration the affine transform that
    carried the baseline's plate onto the frame it was learnt on (`warp`); with one the Z of that frame
    (`z`), from which the footprint is carried to another Z. `bad`: the file could not be understood."""

    warp: np.ndarray | None = None
    z: float | None = None
    bad: str | None = None


def read_track(path: str | None) -> Track | None:
    """The pose saved with the footprint (`--save-track`), None without a file; an unreadable one is a `Track`
    with `bad` (never guessed at)."""
    import numpy as np

    if not path or not Path(path).is_file():
        return None
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        if "warp" in doc:
            warp = np.array(doc["warp"], np.float32)
            if warp.shape != (2, 3) or not np.isfinite(warp).all():
                raise ValueError("warp is not a finite 2x3 matrix")
            return Track(warp=warp)
        z = doc.get("z") if doc.get("kind") == "calibrated" else None
        if (
            isinstance(z, bool)
            or not isinstance(z, (int, float))
            or not math.isfinite(z)
        ):
            raise ValueError("neither a warp nor a calibrated pose with a finite z")
        return Track(z=float(z))
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return Track(bad=f"{path}: {exc}")


def write_track(
    path: str, warp: list[list[float]] | None, pose: dict[str, Any] | None
) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(
        json.dumps({"warp": warp} if warp is not None else pose), encoding="utf-8"
    )


def footprint_numbers(changed: np.ndarray, footprint: np.ndarray) -> dict[str, float]:
    """How much of `footprint` is still changed, and how much changed beyond it (both / footprint area)."""
    import cv2
    import numpy as np

    area = max(1, int(footprint.sum()))
    near = (
        cv2.dilate(
            footprint.astype(np.uint8),
            np.ones((2 * FOOTPRINT_GROW_PX + 1,) * 2, np.uint8),
        )
        > 0
    )
    return {
        "overlap": round(float((changed & footprint).sum()) / area, 4),
        "outside": round(float((changed & ~near).sum()) / area, 4),
        "footprint_px": int(footprint.sum()),
    }


def view_share(cam: CameraModel | None, z: float) -> float | None:
    return None if cam is None else B.bed_in_view(cam, round(z, 1))


@dataclass
class Aligned:
    """The baseline brought onto the frame: its pixels, the region to compare (the plate, grown), the plate
    surface, the mask of pixels that are REAL baseline pixels (`valid`) and the transform that did it (None: none)."""

    base: np.ndarray
    region: np.ndarray
    surface: np.ndarray
    valid: np.ndarray
    warp: np.ndarray | None = None
    corr: float | None = None


def align_baseline(
    base: np.ndarray,
    img: np.ndarray,
    plate: tuple[np.ndarray, np.ndarray],
    *,
    cam: CameraModel | None,
    z: float,
    base_z: float,
    z_tol: float,
    footprint: np.ndarray | None,
    track: np.ndarray | None,
) -> Aligned | str:
    """The baseline as the frame sees it (an `Aligned`), or why it cannot be (a string). `plate` = (region,
    surface) in frame coordinates at `z`. A calibrated camera warps the baseline to Z; without one the plate is
    followed on the picture (`follow_plate`), and the baseline as it stands is kept only within `z_tol`."""
    region, surface = plate
    if cam is not None or abs(z - base_z) < 0.05:
        shifted = baseline_at(base, base_z, z, cam, z_tol)
        if isinstance(shifted, str):
            return shifted
        warp = None if cam is not None else identity()
        return Aligned(shifted[0], region, surface, shifted[1], warp)
    followed = follow_plate(base, img, plate, footprint, track)
    if not isinstance(followed, str):
        return followed
    if abs(z - base_z) <= z_tol:
        return Aligned(base, region, surface, all_real(base), identity())
    return (
        f"the bed moved {abs(z - base_z):.1f} mm since the baseline (Z {base_z:.1f} -> {z:.1f}) and "
        f"the plate cannot be followed on the picture: {followed}"
    )


def coverage_of(al: Aligned) -> float:
    """The share of the plate surface (as the frame sees it) that is backed by real baseline pixels."""
    area = int(al.surface.sum())
    return float((al.valid & al.surface).sum()) / area if area else 0.0


def too_little_baseline(
    cover: float, seen: float | None, cam: CameraModel | None, z: float, base_z: float
) -> dict[str, Any]:
    where = view_share(cam, base_z)
    there = (
        ""
        if where is None
        else f"; the camera sees {where:.0%} of the plate at the baseline's Z {base_z:.1f}"
    )
    why = (
        f"the baseline backs only {cover:.0%} of the plate as the camera sees it at Z {z:.1f} "
        f"(needs {MIN_BASE_COVERAGE:.0%}){there}: it cannot say whether the part is there"
    )
    return blind(why, view=seen, coverage=round(cover, 3), baseline_z=base_z)


def comparable_footprint(
    footprint: np.ndarray | None,
    track: Track | None,
    al: Aligned,
    shape: tuple[int, ...],
    cam: CameraModel | None,
    z: float,
) -> np.ndarray | str | None:
    """The footprint carried to this frame (None: no footprint, or of another size), or why it cannot be (a
    string). Calibrated: from the Z the footprint was learnt at (`Track.z`) by the plate-plane homography;
    without that pose the footprint is in an unknown coordinate system and is not compared. Uncalibrated:
    by the change of the followed plate's affine transform."""
    if footprint is None or footprint.shape != shape:
        return None
    if cam is None:
        if track is not None and track.bad:  # a track that cannot be read is no pose: never the identity
            return f"the saved plate track is unusable ({track.bad})"
        return carry_footprint(
            footprint, None if track is None else track.warp, al.warp
        )
    return carry_calibrated(footprint, track, cam, z)


def carry_calibrated(
    footprint: np.ndarray, track: Track | None, cam: CameraModel, z: float
) -> np.ndarray | str:
    """`footprint` (frame coordinates at the Z it was learnt at, `track.z`) as the calibrated camera sees the
    plate plane at Z `z`, or why it cannot be carried. The part stands on the bed and moves with it; its base
    is on the plate plane, so the homography is exact for the base and approximate for the height of the part
    (a short part early in the print: a few px). A footprint whose area then changes beyond sane bounds, or
    whose pose is unknown, is no evidence: the reading is `blind`."""
    import cv2
    import numpy as np

    if track is None or track.z is None:
        why = track.bad if track is not None and track.bad else "no pose recorded"
        return (
            f"the footprint's pose is unknown ({why}): it cannot be carried to Z {z:.1f}; "
            "it is learnt again from the next healthy reading"
        )
    if abs(z - track.z) < 0.05:
        return footprint
    try:
        h = plate_homography(
            cam, track.z, z, footprint.shape[1] / cam.width, around=footprint
        )
    except ValueError as exc:
        return f"the footprint learnt at Z {track.z:.1f} cannot be carried to Z {z:.1f}: {exc}"
    size = (footprint.shape[1], footprint.shape[0])
    moved = (
        cv2.warpPerspective(
            footprint.astype(np.uint8), h, size, flags=cv2.INTER_NEAREST
        )
        > 0
    )
    before, after = int(footprint.sum()), int(moved.sum())
    lo, hi = FOOTPRINT_AREA_RATIO
    if before == 0 or not lo <= after / before <= hi:
        return (
            f"the footprint learnt at Z {track.z:.1f} has {after} px at Z {z:.1f} (was {before}): "
            "it is out of view or the carrying is not trustworthy"
        )
    return np.asarray(moved)


def observable_numbers(
    img: np.ndarray,
    al: Aligned,
    region: np.ndarray,
    changed: np.ndarray,
    fp: np.ndarray | None,
) -> tuple[float, str]:
    """(the share of the footprint — or, without one, of the compared region — that could have shown a change, what it is)."""
    target, what = (region, "plate region") if fp is None else (fp, "footprint")
    comparable = target & al.valid
    share = RC.observable_share(comparable, img, al.base, changed)
    area, backed = int(target.sum()), int(comparable.sum())
    return (share * backed / area if area else 0.0), what


def measure(
    jpeg: bytes,
    base_jpeg: bytes,
    *,
    reference: Mapping[str, Any] | None = None,
    **kw: Any,
) -> tuple[dict[str, Any], np.ndarray | None, np.ndarray | None]:
    """`measure_frame` plus what makes a reading traceable: the `frame_sha256` of the frame judged and, when the
    caller supplies one, the `reference` receipt (`bed_refs.receipt`: id, generation, sha256, Z, light, ...) of
    the stored reference `base_jpeg` came from, so monitor/finding.json say which reference was used."""
    nums, changed, region = measure_frame(jpeg, base_jpeg, **kw)
    nums["frame_sha256"] = hashlib.sha256(jpeg).hexdigest()
    if reference is not None:
        nums["reference"] = {
            **reference,
            "coverage": nums.get("coverage", reference.get("coverage")),
            "observable": nums.get("observable"),
        }
        nums["baseline_image"] = reference.get("image")
    return nums, changed, region


def measure_frame(
    jpeg: bytes,
    base_jpeg: bytes,
    *,
    device: Device,
    z: float,
    base_z: float,
    footprint: np.ndarray | None = None,
    track: Track | None = None,
    min_view: float = MIN_VIEW,
    z_tol: float = Z_TOL_MM,
    object_selection: Any = None,
) -> tuple[dict[str, Any], np.ndarray | None, np.ndarray | None]:
    """(numbers, changed mask, region) for one frame against the job's baseline. Numbers `status` is `ok`
    or `blind` (with `reason`); `warp` (ok, no calibration) / `pose` (ok, calibrated) is what to save with the
    footprint (`write_track`): the footprint is only carried to another Z from a pose that says where it was learnt.
    `coverage` is the share of the plate backed by real baseline pixels and `observable` the share of the
    footprint (else the plate) that could have shown a change; under MIN_BASE_COVERAGE / MIN_OBSERVABLE, or with
    the toolhead / an over-exposed frame hiding the plate, the answer is `blind`, never numbers."""
    cfg = B.bed_config(device)
    cam = B.camera_model(device, cfg)
    seen = view_share(cam, z)
    if seen is not None and seen < min_view:
        why = f"the camera sees {seen:.0%} of the plate at Z {z:.1f}, under {min_view:.0%}"
        return blind(why, view=seen), None, None
    img, base = B.decode_small(jpeg), B.decode_small(base_jpeg)
    if img.shape != base.shape:
        why = f"the frame is {img.shape[1]}x{img.shape[0]}, the baseline {base.shape[1]}x{base.shape[0]}"
        return blind(why), None, None
    plate = (
        plate_region(device, cfg, z, img.shape[:2]),
        plate_surface(device, cfg, z, img.shape[:2]),
    )
    al = align_baseline(
        base,
        img,
        plate,
        cam=cam,
        z=z,
        base_z=base_z,
        z_tol=z_tol,
        footprint=footprint,
        track=None if track is None else track.warp,
    )
    if isinstance(al, str):
        return blind(al, view=seen), None, None
    cover = coverage_of(al)
    if cover < MIN_BASE_COVERAGE:
        return too_little_baseline(cover, seen, cam, z, base_z), None, None
    hidden = RC.frame_unreadable(img, al.surface) or RC.head_occluder(img)
    if hidden is not None:
        return blind(hidden, view=seen, coverage=round(cover, 3)), None, None
    carried = comparable_footprint(footprint, track, al, img.shape[:2], cam, z)
    if isinstance(carried, str):
        return blind(carried, view=seen, coverage=round(cover, 3)), None, None
    region = al.region & al.valid
    selection_info: dict[str, Any] = {}
    if object_selection is not None:
        from printer_ops.object_selection import parse_selection
        from vision_exclusions import ignored_mask, trim_presence
        try:
            selection = parse_selection(object_selection)
            selection_info = {"excluded_objects": list(selection.excluded_names),
                              "active_objects": list(selection.active_names)}
            if selection.all_excluded:
                return blind("all objects intentionally excluded; no expected part", **selection_info), None, None
            ignored = ignored_mask(selection, cam, z, img.shape[:2])
        except ValueError as exc:
            return blind(str(exc)), None, None
        _, carried, region = trim_presence(region, carried, region, ignored)
        if carried is not None and not carried.any():
            carried = None
            selection_info["relearn"] = "no active pixels left in saved footprint"
    th = B.thresholds_for(cfg)
    d = B.difference(
        al.base, img, region, th.level, th.detrend_px, th.shift_px, th.open_px
    )
    fp = carried
    observable, what = observable_numbers(img, al, region, d.mask, fp)
    if observable < MIN_OBSERVABLE:
        why = (
            f"only {observable:.0%} of the {what} could show a change (clipped white or black in the baseline "
            "and the frame: a pale part on a pale plate, a dark one on a dark plate, the toolhead): uncertain"
        )
        nums = blind(
            why, view=seen, coverage=round(cover, 3), observable=round(observable, 3)
        )
        return nums, None, None
    out: dict[str, Any] = {
        "status": "ok",
        "view": seen,
        "changed": round(d.frac, 4),
        "blob_px": round(d.blob * int(region.sum())),
        "changed_px": int(d.mask.sum()),
        "region_px": int(region.sum()),
        "z": z,
        "baseline_z": base_z,
        "coverage": round(cover, 3),
        "observable": round(observable, 3),
    }
    out.update(selection_info)
    out.update(tracking_numbers(al, plate[1]))
    if cam is not None:
        out["pose"] = {"kind": "calibrated", "z": z}
    if fp is not None:
        out.update(footprint_numbers(d.mask, fp & al.valid))
        if track is not None and track.z is not None:
            out["footprint_pose_z"] = track.z
    return out, d.mask, region


def annotate(
    jpeg: bytes,
    changed: np.ndarray | None,
    region: np.ndarray | None,
    label: str,
    path: Path,
) -> None:
    """The camera frame with the compared region (cyan) and the changed pixels (red), as the bed check draws it."""
    import cv2
    import numpy as np

    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        path.write_bytes(jpeg)
        return
    h, w = img.shape[:2]
    if changed is not None:
        red = (
            cv2.resize(
                changed.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST
            )
            > 0
        )
        img[red] = (0.45 * img[red] + np.array([0, 0, 140])).astype(np.uint8)
    if region is not None:
        roi = cv2.resize(
            region.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST
        )
        contours, _ = cv2.findContours(roi, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(img, contours, -1, (255, 255, 0), max(1, w // 640))
    cv2.putText(
        img,
        label,
        (12, 36),
        cv2.FONT_HERSHEY_SIMPLEX,
        max(0.6, w / 1600),
        (0, 255, 255),
        2,
    )
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    path.write_bytes(buf.tobytes() if ok else jpeg)


def read_mask(path: str | None) -> np.ndarray | None:
    import cv2

    if not path or not Path(path).is_file():
        return None
    m = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    return None if m is None else m > 0


def write_mask(path: str, mask: np.ndarray) -> None:
    import cv2

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(path, mask.astype("uint8") * 255)


USAGE = """bed_part.py check NAME --frame F.jpg (--select [--prev-ref ID] | --baseline B.jpg --baseline-z Z0) --z Z
    [--footprint P.png]
    [--track T.json] [--save-footprint P.png] [--save-track T.json] [--annotated OUT.jpg] [--label TEXT]
    [--min-view 0.5] [--z-tol 2] [--json]
  --prev-generation N: the ledger generation the run last compared under (with --prev-ref).
  --select: the baseline is the stored reference the job watch may use at Z (bed_refselect.py: valid, lit, of this
  plate and camera; never a job frame); the answer carries its `reference` receipt. --prev-ref ID: the reference the
  run used so far; when it is no longer valid the answer is blind with `reference_dropped`.
  The pixel half of `3d printer watch NAME --job` (see lib/printer_ops/jobwatch.py): the changed share of
  the plate region of the frame against the job's empty-plate baseline, and with a footprint how much of it
  is still changed (overlap) and how much changed beyond it (outside). `status` is ok or blind (why).
  Without a camera calibration the plate is followed on the picture from the transform of --track (what
  --save-track wrote with the last healthy footprint), so the baseline survives the bed's move in Z."""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="bed_part.py", add_help=False)
    ap.add_argument("sub", choices=("check",))
    ap.add_argument("name")
    ap.add_argument("--frame", required=True)
    ap.add_argument("--baseline")
    ap.add_argument("--baseline-z", type=float)
    ap.add_argument("--select", action="store_true")
    ap.add_argument("--prev-ref")
    ap.add_argument("--prev-generation", type=int)
    ap.add_argument("--z", type=float, required=True)
    ap.add_argument("--footprint")
    ap.add_argument("--track")
    ap.add_argument("--save-footprint")
    ap.add_argument("--object-context")
    ap.add_argument("--job")
    ap.add_argument("--save-track")
    ap.add_argument("--annotated")
    ap.add_argument("--label", default="")
    ap.add_argument("--min-view", type=float, default=MIN_VIEW)
    ap.add_argument("--z-tol", type=float, default=Z_TOL_MM)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("-h", "--help", action="store_true")
    return ap


def baseline_for(
    args: argparse.Namespace, device: Device, jpeg: bytes
) -> tuple[bytes, float, dict[str, Any] | None] | dict[str, Any]:
    """(the baseline JPEG, its Z, its receipt) for this frame, or the blind numbers saying why there is none.
    `--select`: the stored reference the job watch may use at this Z (bed_refselect: never a job frame);
    `--baseline FILE --baseline-z Z`: that file, as a diagnostic (no receipt, no validity claim)."""
    if not args.select:
        if not args.baseline or args.baseline_z is None:
            raise ValueError(
                "check needs --select, or --baseline FILE and --baseline-z Z"
            )
        return Path(args.baseline).read_bytes(), float(args.baseline_z), None
    import bed_refs
    import bed_refselect as RS

    got = RS.select(device, B.bed_config(device), args.z, jpeg, prev_id=args.prev_ref)
    if isinstance(got, RS.Refusal):
        return blind(
            got.reason,
            **({} if got.dropped is None else {"reference_dropped": got.dropped}),
        )
    data = got.path.read_bytes()
    if (changed := bed_refs.picture_problem(got.meta, data)) is not None:  # swapped between the selection and now
        return blind(f"the reference {got.meta.get('id')} {changed}")
    return data, got.z, got.receipt()


def reference_switched(
    args: argparse.Namespace, receipt: dict[str, Any] | None, calibrated: bool
) -> dict[str, Any] | None:
    """What changed since the run's last reading, when it compared against another reference (id) or the same one
    under another ledger generation (`--prev-ref`, `--prev-generation`); None when nothing did or no run is cached."""
    if receipt is None or not args.prev_ref:
        return None
    was = (args.prev_ref, args.prev_generation)
    now = (receipt.get("id"), receipt.get("generation"))
    same_generation = was[1] is None or was[1] == now[1]
    if same_generation and (was[0] == now[0] or calibrated):
        # calibrated: moving to another reference of the bank (another Z) keeps the footprint, which lives in camera
        # coordinates with the Z it was learnt at (`carry_calibrated`); a reset or new generation never does
        return None
    return {
        "from": was[0],
        "to": now[0],
        "generation_from": was[1],
        "generation_to": now[1],
    }


def run_check(args: argparse.Namespace) -> dict[str, Any]:

    from printer_ops.devices import get_device

    device = get_device(args.name)
    jpeg = Path(args.frame).read_bytes()
    object_selection = None
    if getattr(args, "object_context", None):
        try:
            doc = json.loads(Path(args.object_context).read_text())
            if doc.get("filename") != args.job or doc.get("frame_sha256") != hashlib.sha256(jpeg).hexdigest():
                return blind("object selection belongs to another job or frame")
            object_selection = doc["selection"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return blind(f"unreadable object selection: {exc}")
    chosen = baseline_for(args, device, jpeg)
    if isinstance(chosen, dict):  # no reference to compare against: blind, with why
        chosen["frame_sha256"] = hashlib.sha256(jpeg).hexdigest()
        return chosen
    base, base_z, receipt = chosen
    switched = reference_switched(
        args, receipt, B.camera_model(device, B.bed_config(device)) is not None
    )
    # a footprint and a track are image-space evidence made against the reference the run used so far: against another
    # reference (a reset, a bank switch, a new ledger generation) they are not carried over
    nums, changed, region = measure(
        jpeg,
        base,
        reference=receipt,
        device=device,
        z=args.z,
        base_z=base_z,
        footprint=None if switched else read_mask(args.footprint),
        track=None if switched else read_track(args.track),
        min_view=args.min_view,
        z_tol=args.z_tol,
        object_selection=object_selection,
    )
    if switched:
        nums["reference_changed"] = switched
    warp = nums.pop("warp", None)
    pose = nums.pop("pose", None)
    if args.annotated:
        annotate(
            jpeg,
            changed,
            region,
            args.label or f"{nums['status']} {nums.get('changed', '')}",
            Path(args.annotated),
        )
        nums["annotated"] = args.annotated
    if args.save_footprint and changed is not None:
        write_mask(args.save_footprint, changed)
        nums["footprint_saved"] = args.save_footprint
        if args.save_track and (warp is not None or pose is not None):
            write_track(args.save_track, warp, pose)
    return nums


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 1
    args = build_parser().parse_args(argv)
    if args.help:
        print(USAGE)
        return 0
    out = run_check(args)
    print(
        json.dumps(out, default=str)
        if args.json
        else json.dumps(out, indent=1, default=str)
    )
    return 0


if __name__ == "__main__":
    from errors import ThreeDError

    try:
        sys.exit(main(sys.argv[1:]))
    except ThreeDError as exc:
        print(exc.render(), file=sys.stderr)
        sys.exit(exc.exit_code)
