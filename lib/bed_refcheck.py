"""bed_refcheck.py — is a picture good enough to be an empty-bed reference, and is a job frame readable? (#789)

Pure pixel tests, numpy + OpenCV imported lazily (the pixel tools run through cli.pyrun with BED_DEPS). No
printer, no network, no files. Two callers:

  reference capture / `reference --check`   `frame_validity`: the plate is in the frame, lit, not blown out.
  the job watch (bed_part.measure)          `head_occluder`, `frame_unreadable`, `observable_share`: when the
                                            frame cannot show a change, the answer is `blind`, never `gone`.

THRESHOLDS are set on the repo fixtures (tests/data/bed, tests/data/jobwatch), numbers measured on the plate
surface at 480 px width:

  fixture                         plate px  view   luma p5/p50/p95   clipped(>=250)  dark(<=20)
  u1_z10_clear_ref.jpg              36162   0.980    35 / 109 / 226      1.2 %          0.1 %
  u1_z200_clear_ref.jpg              2969   0.149    16 /  38 /  97      0.0 %          8.6 %   (the U1 parks at 200)
  u1_z200_clear_ref_1016.jpg         2969   0.149    15 /  35 /  76      0.0 %         16.6 %
  k1_z125_clear_ref.jpg             43194   (roi)    39 / 120 / 192      0.1 %          0.1 %
  k1_z125_clear_later.jpg (dark)    43194   (roi)    27 / 110 / 193      0.2 %          2.7 %

A reference now requires at least 85% verified plate visibility, 2000 plate pixels, a plate median
of at least 25 and at most 25% clipped pixels. Legacy Z200 views above remain diagnostic images
and are not admissible references. Unknown visibility, a flat image and detected head occlusion
are rejected. These thresholds are conservative design choices; the head detector is heuristic.

JOB FRAMES are judged looser: the 2026-11-30 u1 frames of a white, clipped part on the plate have 27-30 % of the
plate clipped and 15-31 % dark while the plate is plainly readable, so a frame is `unreadable` only when more
than half of the plate surface is clipped or more than 60 % dark, or the whole frame has no contrast (luma std < 8:
a covered lens at an intermediate grey passes both the dark and the clipped rules). Where the picture cannot carry a change
(a pixel clipped or black in BOTH the baseline and the frame: a white part on a white plate, a black one on a
black plate) the pixel is not evidence of absence; `observable_share` counts the share of the footprint that
could have shown a change, and under `MIN_OBSERVABLE` the answer is uncertainty.

HEAD OCCLUDER: the toolhead passing close to the camera is out of focus, large and smooth. The decisive frame
of the incident has its largest smooth lit region (local std < 3 on a 9 px window, luma 40..249: a clipped region is `unreadable`, not an occluder) at 16.7 % of the
frame; every other frame of the fixtures and of the incident's context is at or under 9.5 % (a big white part
standing on the plate is 9 %, the machine background 1..6 %). `OCCLUDER_MIN_SHARE` is 15 %. A giant smooth
white part can trip it: that reads `blind` (uncertain), which is the safe side.

LIMITS: this is a hand-tuned heuristic (one threshold tuned on one saved incident frame plus the repo's fixtures),
NOT a learned model and not a reliable detector. A head that is sharp, far from the lens or only partly in view
is missed (the other blind rules, the two-readings vote and the valid-reference requirement are what remain); a
huge smooth white part can trip it (a blind reading, the safe side). "No occluder found" never proves the view
is clear.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

VALIDATOR_VERSION = 2
MIN_REF_VIEW = 0.85  # a reference must show most of the plate, not just an empty corner
MIN_PLATE_PX = 2000
MIN_MEDIAN_LUMA = 25.0
MAX_REF_CLIPPED = 0.25
CLIP_LEVEL = 250  # luma at or above: the sensor/JPEG is saturated
DARK_LEVEL = 20  # luma at or below: black, a dark part cannot show on it
FRAME_MAX_CLIPPED = 0.5
FRAME_MAX_DARK = 0.6
LOW_CONTRAST_STD = 8.0  # luma spread of the whole frame below which it shows no scene (a uniformly grey frame)
MIN_OBSERVABLE = 0.5
OCCLUDER_MIN_SHARE = 0.15
SMOOTH_STD = 3.0
SMOOTH_WINDOW = 9
SMOOTH_MIN_LUMA = 40


@dataclass
class Validity:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


def luma(img: np.ndarray) -> np.ndarray:
    import cv2

    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def plate_stats(img: np.ndarray, surface: np.ndarray) -> dict[str, Any]:
    """Luma percentiles and the clipped / dark shares of the plate surface pixels."""
    import numpy as np

    px = luma(img)[surface]
    if px.size == 0:
        return {
            "plate_px": 0,
            "luma_p5": None,
            "luma_p50": None,
            "luma_p95": None,
            "clipped_share": None,
            "dark_share": None,
        }
    p5, p50, p95 = (float(v) for v in np.percentile(px, [5, 50, 95]))
    return {
        "plate_px": int(px.size),
        "luma_p5": round(p5, 1),
        "luma_p50": round(p50, 1),
        "luma_p95": round(p95, 1),
        "clipped_share": round(float((px >= CLIP_LEVEL).mean()), 4),
        "dark_share": round(float((px <= DARK_LEVEL).mean()), 4),
    }


def frame_validity(
    img: np.ndarray, surface: np.ndarray, view: float | None = None
) -> Validity:
    """May this picture be an empty-bed reference? `view`: the calibrated share of the plate in the frame
    (None without a calibration: the surface mask is all there is). Reasons are sentences for the owner."""
    m = plate_stats(img, surface)
    m["plate_view"] = None if view is None else round(float(view), 4)
    why: list[str] = []
    if view is None:
        why.append("plate visibility is unverified: calibrate this camera/view before taking a reference")
    elif not MIN_REF_VIEW <= view <= 1:
        why.append(
            f"only {view:.0%} of the plate is in the camera's view (needs {MIN_REF_VIEW:.0%}): the plate is not visible"
        )
    if m["plate_px"] < MIN_PLATE_PX:
        why.append(
            f"only {m['plate_px']} plate pixels in the frame (needs {MIN_PLATE_PX})"
        )
    else:
        if m["luma_p50"] < MIN_MEDIAN_LUMA:
            why.append(
                f"too dark: the plate's median brightness is {m['luma_p50']:.0f} of 255 (needs {MIN_MEDIAN_LUMA:.0f}); "
                "the frame was not taken in the light"
            )
        if m["clipped_share"] > MAX_REF_CLIPPED:
            why.append(
                f"over-exposed: {m['clipped_share']:.0%} of the plate is clipped white (at most {MAX_REF_CLIPPED:.0%})"
            )
    spread = float(luma(img).std())
    m['contrast_std'] = round(spread, 3)
    m['occluder_share'] = round(smooth_blob_share(img), 4)
    m['occlusion_checked'] = True
    if spread < LOW_CONTRAST_STD:
        why.append('low contrast: covered or unreadable reference camera')
    if m['occluder_share'] >= OCCLUDER_MIN_SHARE:
        why.append('possible head occlusion: park the head away and inspect the whole plate')
    return Validity(not why, why, m)


def frame_unreadable(img: np.ndarray, surface: np.ndarray) -> str | None:
    """Why a JOB frame cannot show the plate at all (mostly clipped or black), or None."""
    m = plate_stats(img, surface)
    if m["plate_px"] == 0:
        return "no plate pixels in the frame"
    if m["clipped_share"] > FRAME_MAX_CLIPPED:
        return f"over-exposed: {m['clipped_share']:.0%} of the plate is clipped white"
    if m["dark_share"] > FRAME_MAX_DARK:
        return f"too dark: {m['dark_share']:.0%} of the plate is black"
    spread = float(luma(img).std())
    if spread < LOW_CONTRAST_STD:  # an obscured lens or a stuck sensor: neither dark nor clipped, but no scene
        return f"low contrast: the whole frame varies by {spread:.1f} of 255 (needs {LOW_CONTRAST_STD:g})"
    return None


def smooth_blob_share(img: np.ndarray) -> float:
    """The largest connected region of smooth, lit pixels as a share of the frame (see the module docstring)."""
    import cv2
    import numpy as np

    g = cv2.GaussianBlur(luma(img), (5, 5), 0).astype(np.float32)
    k = (SMOOTH_WINDOW, SMOOTH_WINDOW)
    mean, sq = cv2.blur(g, k), cv2.blur(g * g, k)
    std = np.sqrt(np.maximum(sq - mean * mean, 0.0))
    raw = ((std < SMOOTH_STD) & (g > SMOOTH_MIN_LUMA) & (g < CLIP_LEVEL)).astype(
        np.uint8
    )
    smooth = cv2.morphologyEx(raw, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(smooth)
    return float(stats[1:, cv2.CC_STAT_AREA].max()) / smooth.size if n > 1 else 0.0


def head_occluder(img: np.ndarray) -> str | None:
    """Why a large smooth object (the toolhead close to the camera) hides the view, or None."""
    share = smooth_blob_share(img)
    if share < OCCLUDER_MIN_SHARE:
        return None
    return (
        f"a large smooth object covers {share:.0%} of the camera view (the toolhead close to the lens?): "
        "the plate cannot be read"
    )


def extreme(gray: np.ndarray) -> np.ndarray:
    """Pixels that cannot carry a change: clipped white or black."""
    return (gray >= CLIP_LEVEL) | (gray <= DARK_LEVEL)


def observable_share(
    mask: np.ndarray, frame: np.ndarray, base: np.ndarray, changed: np.ndarray
) -> float:
    """The share of `mask` (the footprint, or the plate region) in which a change could have been seen: a pixel
    that DID change is observable by definition; one that did not counts only when neither the frame nor the
    baseline is clipped or black there (white on white, black on black: no evidence of absence)."""
    area = int(mask.sum())
    if area == 0:
        return 0.0
    dead = extreme(luma(frame)) | extreme(luma(base))
    return float((mask & (changed | ~dead)).sum()) / area
