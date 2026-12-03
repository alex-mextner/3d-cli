"""bed_state.py — the pixel half of the printer bed state (issue #303): is the bed clear, is the plate on.

Run through cli.pyrun with numpy + OpenCV by `3d printer bed` (status / reference) and by
`3d printer watch` (one `monitor` child per printer with `watch.bed.enabled`). Config, the
state file, the watch child, the start gate and the clear acknowledgement are stdlib code in
printer_ops/bed.py.

HOW IT DECIDES: against a reference frame of the EMPTY bed WITH the plate, taken by
  `3d printer bed reference NAME --capture` at a toolhead Z the printer rests at after a job
  (U1: Z 200 after PRINT_END/CANCEL_PRINT, Z 10 after a G28; K1 SE END_PRINT: half of Z max).
  The bed moves in Z on both printers, so a reference only stands for the bed at a Z where the
  camera sees the same picture: with a camera calibration, where the projected bed (and the
  volume above it) moved under `match_px` pixels of the 480-px frame (`ZMatch`; the U1 parks at
  toolhead Z 199.7 or 200.3 depending on the job's mesh and Z offset), else within `z_tol_mm`.
  Both frames are decoded at reduced size (480 px wide), blurred, the current one is mapped onto
  the reference colour by a robust per-channel gain/offset fit inside the ROI (auto-exposure and
  room light change the whole frame, a part changes a region), and the pixels still off by more
  than `level` count as changed. When the light differs from the reference's (day vs night, the
  printer's light on vs off, a gamma) that is not enough: lib/bed_norm.py adds the local texture as a
  second channel and a pixel needs both to count (`_under_light_change`).
    view:  with a calibration, under `view_min` of the bed footprint in the frame at this Z (the
           U1 bed at Z >= ~215, Z 275 after a home: none of it) -> unknown, "out of the camera's
           view" — no reference can fix that, and none is captured there.
    bed:   changed share of the bed ROI <= clear_max -> clear; >= occupied_min -> occupied;
           in between -> unknown (a small part or a shadow: look at the frame).
    plate: with a `--no-plate` reference too, whichever reference the bed surface matches
           better; with the plate reference only, most of the surface changed -> missing
           (plate off, or the bed covered); surface under 2% of the frame -> unknown.
  ROI: fleet `watch.bed.roi` (a polygon of the bed in the frame at the reference Z) if given,
  else the camera calibration (vision_geometry: bed surface and the volume above it up to
  `volume_height_mm`, projected at the reference Z), else the whole frame.

CHEAP (monitor): nothing is grabbed while the printer prints. Otherwise one snapshot per
  `interval_s`; identical bytes are skipped (the U1 rewrites its monitor.jpg every ~4 s); a new
  frame costs one reduced JPEG decode and one masked difference against the previous frame.
  The classifier runs only when frames changed and then stayed still for `settle_frames`
  frames (a hand in the chamber is not judged), and once at start.

OUTPUT (monitor): one JSON object per stdout line — `{"event": {...}}` on a transition
  (bed_clear, bed_occupied, plate_present, plate_missing, and the warning bed_unknown when the
  first verdict after a job cannot tell; printer_ops.bed.transitions) and `{"state": {...}}`
  after each verdict; logs on stderr. Evidence frames (ROI outlined, changed pixels red) go to
  ~/.cache/3d-cli/vision/bed/.

READ-ONLY except `watch.bed.clear_ack` (printer_ops/bed.py WRITES), the auto view of `status`
(lib/bed_view.py: a Z-only move of the bed to where the camera sees the whole plate, and back) and the
printer's light (printer_ops/bed_light.py: on before a frame of `status`/`check`/`reference --capture`,
back as found after; the `monitor` only reads idle frames and never touches it).
"""

from __future__ import annotations

import argparse
import functools
import json
import math
import re
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

LIB = Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from printer_ops.bed import (  # noqa: E402
    AUTO_VIEW_SETTLE_S,
    CLEAR,
    MISSING,
    OCCUPIED,
    PRESENT,
    PRINTING,
    QUIET_STATES,
    UNKNOWN,
    BedConfig,
    bed_config,
    clear_ack,
    evidence_dir,
    read_calibration,
    read_state,
    refs_dir,
    state_path,
    transitions,
    write_state,
)
from printer_ops.bed_light import LightSession, write_block  # noqa: E402

import bed_refs  # noqa: E402
from bed_view import view_in_progress  # noqa: E402

if TYPE_CHECKING:
    import numpy as np

    from bed_norm import LightStats

    from printer_ops.devices import Device
    from vision_geometry import CameraModel

MAX_Z_MM = 1000.0  # ceiling for the search for a Z the camera sees: above any printer's Z travel
PROC_W = 480  # processing width; a 1920x1080 frame is decoded at 1/4, a 1280x720 one at 1/2
ACTIVE = ("printing", "paused", "busy")  # base.py states in which the bed belongs to the job
_REDUCED = {1: "IMREAD_COLOR", 2: "IMREAD_REDUCED_COLOR_2", 4: "IMREAD_REDUCED_COLOR_4", 8: "IMREAD_REDUCED_COLOR_8"}


def _log(msg: str) -> None:
    print(f"bed: {msg}", file=sys.stderr, flush=True)


@dataclass(frozen=True)
class Thresholds:
    """Tuned on real frames (tests/data/bed): the U1 removal of 2026-10-14 at Z 200 (parts: 20 %
    of the bed view changed, largest region ~2260 px; 25 min of drifting light after the removal:
    0 px) and the K1 SE empty bed in daylight vs a dark room (largest region 74 px, a glare at the
    plate edge). A 16 px square (a ~15 mm part on the K1 SE) is ~300 px, a 12 px one ~190 px."""

    level: float = 25.0          # per-pixel colour difference after alignment that counts as changed
    detrend_px: int = 61         # objects: median window removing smooth light gradients (odd px)
    edge_px: int = 3             # objects are judged this far inside the ROI border
    clear_blob_px: int = 100     # clear: the largest changed region is smaller than this ...
    clear_max: float = 0.03      # ... and at most this share of the bed ROI changed
    occupied_blob_px: int = 200  # occupied: a changed region at least this big ...
    occupied_min: float = 0.08   # ... or at least this share of the bed ROI changed
    plate_missing_min: float = 0.6  # plate reference only: changed share of the surface = plate off
    plate_tie: float = 0.02       # both references: |with-plate - bare-bed| below this -> plate unknown
    surface_min: float = 0.02    # bed surface share of the frame below which the plate is not judged
    change_min: float = 0.01     # frame-to-frame changed share that counts as "something moved"
    settle_frames: int = 3       # unchanged frames after a change before the bed is judged
    match_px: float = 1.5        # calibrated: a reference stands for a Z where the bed view moved less
    view_min: float = 0.10       # calibrated: bed footprint share in the frame below which nothing is judged
    shift_px: int = 3            # objects: a pixel matching the reference within this many px counts as unchanged
    open_px: int = 5             # objects: changed regions are opened with this square kernel (thinner lines go)
    low_view: float = 0.5        # calibrated: under this share of the bed in the frame the ROI is mostly the room ...
    occupied_blob_low_px: int = 1200  # ... and only a region this big (or occupied_min of the ROI) says occupied
    light_norm: int = 1          # 1: when the light differs from the reference's, a pixel needs colour AND texture change (0: off)


TH = Thresholds()


def thresholds_for(cfg: BedConfig) -> Thresholds:
    """The thresholds of one printer: the tuned defaults with its `watch.bed.thresholds` applied."""
    return replace(TH, **{k: type(getattr(TH, k))(v) for k, v in cfg.thresholds})


# ---- pixels ---------------------------------------------------------------------------------

def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from the first SOFn marker, or None."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + seg
    return None


def decode_small(data: bytes) -> np.ndarray:
    """BGR frame PROC_W wide, decoded at the largest JPEG reduction that keeps >= PROC_W.
    The K1 SE mjpg-streamer pads the entropy data with zeros before EOI (#250): dropped."""
    import cv2
    import numpy as np

    body = data.rstrip(b"\x00")
    if body.endswith(b"\xff\xd9"):
        body = body[:-2].rstrip(b"\x00") + b"\xff\xd9"
    size = jpeg_size(body)
    reduce = next((r for r in (8, 4, 2) if size and size[0] // r >= PROC_W), 1)
    img = cv2.imdecode(np.frombuffer(body, np.uint8), getattr(cv2, _REDUCED[reduce]))
    if img is None:
        raise ValueError("not a decodable JPEG")
    if img.shape[1] != PROC_W:
        h = max(1, round(img.shape[0] * PROC_W / img.shape[1]))
        img = cv2.resize(img, (PROC_W, h), interpolation=cv2.INTER_AREA)
    return img


def align(cur: np.ndarray, ref: np.ndarray, roi: np.ndarray) -> np.ndarray:
    """`cur` (float32) mapped onto `ref`'s colours: per channel a*x + b fitted inside `roi` on
    the best-matching 60 % of the pixels (three refits), so a part or a hand does not bend the
    fit and a global exposure/white-balance change disappears."""
    import numpy as np

    out = np.empty(cur.shape, np.float32)
    for c in range(cur.shape[2]):
        x, y = cur[..., c][roi], ref[..., c][roi]
        a, b = 1.0, 0.0
        keep = np.ones(x.shape, bool)
        for _ in range(3):
            xs, ys = x[keep], y[keep]
            if xs.size < 16:
                break
            var = float(xs.var())
            # least squares y = a*x + b; a flat region keeps the gain and fits the offset only
            a = min(max(float(((xs - xs.mean()) * (ys - ys.mean())).mean()) / var, 0.25), 4.0) if var > 1.0 else 1.0
            b = float(ys.mean()) - a * float(xs.mean())
            r = np.abs(a * x + b - y)
            keep = r <= np.quantile(r, 0.6)
        out[..., c] = a * cur[..., c] + b
    return out


@dataclass
class Diff:
    frac: float           # changed share of the ROI
    blob: float           # largest connected changed region, share of the ROI
    mask: np.ndarray      # bool, changed pixels


def _best_shift(cur: np.ndarray, ref: np.ndarray, shift: int) -> np.ndarray:
    """`cur - ref` where, per pixel, `ref` is taken from the neighbour within `shift` px that matches `cur`
    best (largest channel difference smallest): a picture that moved a pixel or two (the bed parked at another
    Z, a vibrating camera) leaves a line along every edge of the scene, not a changed region."""
    import cv2
    import numpy as np

    h, w = ref.shape[:2]
    padded = cv2.copyMakeBorder(ref, shift, shift, shift, shift, cv2.BORDER_REPLICATE)
    best = cur - ref
    best_abs = np.abs(best).max(axis=2)
    for dy in range(-shift, shift + 1):
        for dx in range(-shift, shift + 1):
            if dx == 0 and dy == 0:
                continue
            signed = cur - padded[shift + dy:shift + dy + h, shift + dx:shift + dx + w]
            mag = np.abs(signed).max(axis=2)
            better = mag < best_abs
            best = np.where(better[..., None], signed, best)
            best_abs = np.where(better, mag, best_abs)
    return best


def difference(ref: np.ndarray, cur: np.ndarray, roi: np.ndarray, level: float = TH.level,
               detrend: int = 0, shift: int = 0, open_px: int = 3, norm: bool = False) -> Diff:
    """Changed pixels of `cur` against `ref` inside `roi` after `align`. `detrend` (odd px > 0)
    also subtracts the median of the signed difference over that window: a light gradient or a
    reflection that moved with the room light is smooth and goes, a part narrower than half the
    window stays (used for objects; the plate test keeps the plain difference). `shift` (px) lets a
    pixel match anything within that distance in the reference, and changed regions are opened with an
    `open_px` square: what is left is a patch of new colour, not the outline of an unchanged scene.
    `norm` (the frames differ in light, bed_norm.py): a pixel also needs the local texture to have changed."""
    import cv2
    import numpy as np

    area = int(roi.sum())
    if area == 0:
        return Diff(0.0, 0.0, np.zeros(roi.shape, bool))
    r = cv2.GaussianBlur(ref, (5, 5), 0).astype(np.float32)
    c = cv2.GaussianBlur(cur, (5, 5), 0).astype(np.float32)
    aligned = align(c, r, roi)
    signed = _best_shift(aligned, r, shift) if shift > 0 else aligned - r
    if detrend > 1:
        signed[~roi] = 0.0
        packed = np.clip(signed / 2 + 128, 0, 255).astype(np.uint8)
        signed -= (cv2.medianBlur(packed, detrend | 1).astype(np.float32) - 128) * 2
    d = np.abs(signed).max(axis=2)
    changed = (d > level) & roi
    if norm:
        import bed_norm

        changed = bed_norm.confirm(changed, bed_norm.structure_changed(ref, cur, roi, shift))
    changed = changed.astype(np.uint8)
    changed = cv2.morphologyEx(changed, cv2.MORPH_OPEN, np.ones((open_px, open_px), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(changed)
    blob = int(stats[1:, cv2.CC_STAT_AREA].max()) if n > 1 else 0
    return Diff(float(changed.sum()) / area, blob / area, changed.astype(bool))


# ---- references -----------------------------------------------------------------------------

@dataclass
class Reference:
    kind: str             # "plate" | "noplate"
    z: float | None
    ts: float
    roi_source: str
    image: np.ndarray     # PROC_W-wide BGR
    volume: np.ndarray    # bool: where objects on the bed show
    surface: np.ndarray   # bool: the bed surface (plate)
    path: Path
    light: str = bed_refs.LIGHT_UNKNOWN   # the printer's light when it was taken: on | off | unknown
    plate: str = bed_refs.DEFAULT_PLATE   # `watch.bed.plate` when it was taken
    id: str | None = None                 # the record's `id` (the JPEG's hash for a legacy record)
    status: str = bed_refs.UNVALIDATED    # bed_refs.assess without a live identity (no plate/camera/age check)
    reasons: tuple[str, ...] = ()
    generation: int | None = None         # the ledger generation it was assessed under
    meta: dict[str, Any] = field(default_factory=dict)  # the record as stored

    @property
    def assessment(self) -> bed_refs.Assessment:
        return bed_refs.Assessment(self.status, self.reasons, self.id, self.generation)


def polygon_mask(poly: tuple[tuple[float, float], ...], shape: tuple[int, int]) -> np.ndarray:
    import cv2
    import numpy as np

    h, w = shape
    mask: np.ndarray = np.zeros((h, w), np.uint8)
    pts = np.array([[round(x * (w - 1)), round(y * (h - 1))] for x, y in poly], np.int32)
    cv2.fillPoly(mask, [pts], 1)
    return mask.astype(bool)


def camera_model(device: Device, cfg: BedConfig) -> CameraModel | None:
    """The camera calibration the ROI comes from (None with a `watch.bed.roi` polygon or none)."""
    if cfg.roi is not None:
        return None
    from vision_geometry import bundled_calibration, load_calibration

    return load_calibration(device.name) or (bundled_calibration(device.model) if device.model else None)


def build_masks(device: Device, cfg: BedConfig, z: float, shape: tuple[int, int]) -> tuple[Any, Any, str]:
    """(volume, surface, where the ROI came from) for a reference taken at gcode Z `z`."""
    import numpy as np

    if cfg.roi is not None:
        m = polygon_mask(cfg.roi, shape)
        return m, m, f"{device.name}.watch.bed.roi"
    from vision_geometry import bed_mask, prism_mask

    cam = camera_model(device, cfg)
    if cam is not None:
        x0, y0, x1, y1 = cam.bed
        bed = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        surface = bed_mask(cam, z, shape) > 0
        # the whole volume_height_mm above the bed at any Z (volume_mask stops at min(z, height),
        # the print's height while printing: at the U1's Z 10 rest that would be 10 mm)
        volume = surface | (prism_mask(cam, z, shape, [bed], 0.0, cfg.volume_height_mm) > 0)
        return volume, surface, f"camera calibration, bed + {cfg.volume_height_mm:g} mm above it at Z {z:.1f}"
    full: np.ndarray = np.ones(shape, bool)
    return full, full, "whole frame (no camera calibration and no watch.bed.roi)"


def _bed_points(cam: CameraModel, heights: tuple[float, ...], n: int) -> np.ndarray:
    """An n x n grid over the bed rectangle at each height above the bed (mm)."""
    import numpy as np

    x0, y0, x1, y1 = cam.bed
    gx: np.ndarray
    gy: np.ndarray
    gx, gy = np.meshgrid(np.linspace(x0, x1, n), np.linspace(y0, y1, n))
    return np.concatenate([np.c_[gx.ravel(), gy.ravel(), np.full(gx.size, h)] for h in heights])


def _in_frame(cam: CameraModel, px: np.ndarray) -> np.ndarray:
    import numpy as np

    return (np.isfinite(px).all(axis=1) & (px[:, 0] >= 0) & (px[:, 0] < cam.width)
            & (px[:, 1] >= 0) & (px[:, 1] < cam.height))


@functools.lru_cache(maxsize=512)
def bed_in_view(cam: CameraModel, z: float) -> float:
    """Share of the bed footprint inside the camera frame with the bed at gcode Z `z`."""
    return float(_in_frame(cam, cam.project(_bed_points(cam, (0.0,), 41), z)).mean())


@functools.lru_cache(maxsize=512)
def view_shift_px(cam: CameraModel, z0: float, z1: float, height_mm: float) -> float:
    """Largest move, in pixels of the PROC_W frame, of a bed point or a point `height_mm` above it
    that is in the frame at either Z, when the bed goes from Z `z0` to `z1` (inf: nothing in view, or a point in view at one Z is behind the camera at the other)."""
    import numpy as np

    pts = _bed_points(cam, (0.0, height_mm), 9)
    a, b = cam.project(pts, z0), cam.project(pts, z1)
    fa, fb = np.isfinite(a).all(axis=1), np.isfinite(b).all(axis=1)
    in_a, in_b = _in_frame(cam, a), _in_frame(cam, b)
    if ((in_a & ~fb) | (in_b & ~fa)).any():  # in the frame at one Z, behind the camera at the other
        return math.inf
    seen = in_a | in_b
    if not seen.any():
        return math.inf
    return float(np.linalg.norm(a[seen] - b[seen], axis=1).max()) * PROC_W / cam.width


@dataclass(frozen=True)
class ZMatch:
    """When a reference taken at one Z stands for the bed at another, and whether the camera sees
    the bed at a Z at all: from the camera calibration when there is one (the picture moved under
    `max_px`), else the plain distance `z_tol` (a `watch.bed.roi` polygon knows nothing of Z)."""

    z_tol: float = 0.5
    cam: CameraModel | None = None
    height_mm: float = 80.0
    max_px: float = TH.match_px
    views: tuple[tuple[float, float], ...] = ()  # (toolhead Z, share of the plate in the frame): learnt or declared

    def __call__(self, ref_z: float | None, z: float | None) -> bool:
        if ref_z is None or z is None:
            return False
        if self.cam is None:
            return abs(ref_z - z) <= self.z_tol
        return view_shift_px(self.cam, round(ref_z, 2), round(z, 2), self.height_mm) <= self.max_px

    def in_view(self, z: float | None) -> float | None:
        """Share of the bed in the frame at `z`: from `views` (`3d printer bed calibrate`, `watch.bed.views`;
        None beyond the Zs they cover) else from the camera calibration; None without either or a Z."""
        if z is None:
            return None
        if self.views:
            return _interp_view(self.views, z)
        return None if self.cam is None else bed_in_view(self.cam, round(z, 1))

    def picker_view(self, z: float) -> float | None:
        """`bed_view`'s view(z): the share in the frame. Without a calibration or views the plate is in the
        frame by definition (a roi polygon): 1.0. With views, a Z beyond them is not known to show it: 0.0."""
        seen = self.in_view(z)
        if seen is not None:
            return seen
        return 0.0 if self.views else (1.0 if self.cam is None else None)

    def nearest_view(self, z: float, view_min: float) -> float | None:
        """The highest Z (5 mm steps) at or below `min(z, MAX_Z_MM)` where at least `view_min` of the bed is in view."""
        top = min(z, MAX_Z_MM)  # a typo'd --z of 1e9 must not walk 2e8 steps
        return next((top - 5 * i for i in range(int(top // 5) + 1) if (self.in_view(top - 5 * i) or 0.0) >= view_min),
                    None)


def _interp_view(views: tuple[tuple[float, float], ...], z: float) -> float | None:
    """The share of the plate in the frame at `z`, interpolated linearly between the Zs of `views`; None beyond
    them (the camera is never guessed to see the plate where nobody looked)."""
    if not views[0][0] <= z <= views[-1][0]:
        return None
    for (z0, f0), (z1, f1) in zip(views, views[1:], strict=False):
        if z0 <= z <= z1:
            return f0 if z1 == z0 else f0 + (f1 - f0) * (z - z0) / (z1 - z0)
    return views[-1][1]


def _views_for(device: Device, cfg: BedConfig, cam: CameraModel | None) -> tuple[tuple[float, float], ...]:
    """The Z views in force: `watch.bed.views` when the owner declared them, else what `bed calibrate` learnt
    for a printer that has neither a camera calibration nor a `watch.bed.roi`."""
    if cfg.views:
        return cfg.views
    if cam is not None or cfg.roi is not None:
        return ()
    learnt = read_calibration(device.name)
    return () if learnt is None else learnt.views


def z_match(device: Device, cfg: BedConfig) -> ZMatch:
    cam = camera_model(device, cfg)
    return ZMatch(cfg.z_tol_mm, cam, cfg.volume_height_mm, thresholds_for(cfg).match_px, _views_for(device, cfg, cam))


def out_of_view(match: ZMatch, z: float | None, th: Thresholds = TH) -> str | None:
    """Why the camera cannot judge the bed at `z` (calibrated bed out of the frame), or None."""
    seen = match.in_view(z)
    if seen is None or seen >= th.view_min:
        return None
    assert z is not None
    back = match.nearest_view(z, th.view_min)
    where = f"; it sees the bed again at Z {back:.0f} or below" if back is not None else ""
    return (f"the bed is out of the camera's view at Z {z:.1f} (camera calibration: {seen:.0%} of it in the "
            f"frame, under {th.view_min:.0%}){where}")


def reference_files(d: Path) -> list[Path]:
    """The reference meta files of a printer's data dir (calibration.json lies beside them: not a reference;
    ledger/ and archive/ are subdirectories and never match)."""
    return sorted(p for p in d.glob("*.json") if bed_refs.is_reference_file(p))


class RefStore:
    """The references of one printer, re-read when the directory changes."""

    def __init__(self, printer: str) -> None:
        self.printer = printer
        self.dir = refs_dir(printer)
        self._sig: tuple[tuple[str, int], ...] | None = None
        self._refs: list[Reference] = []

    def signature(self) -> tuple[tuple[str, int], ...]:
        try:
            files = tuple(sorted((p.name, p.stat().st_mtime_ns) for p in reference_files(self.dir)))
            files += tuple(sorted((j.name, _mtime_ns(j)) for j in (_sibling(p, ".jpg") for p in reference_files(self.dir))))  # a swapped picture reloads
            return (*files, ("ledger", _mtime_ns(bed_refs.ledger_path(self.printer, self.dir))))  # a reset reloads
        except OSError:
            return ()

    def load(self) -> list[Reference]:
        sig = self.signature()
        if sig != self._sig:
            try:
                ledger = bed_refs.load_ledger(self.printer, self.dir)
            except bed_refs.LedgerError as exc:  # fail closed: no reference is trusted while the ledger is unreadable
                _log(f"no references for {self.printer}: {exc}")
                self._sig, self._refs = sig, []
                return self._refs
            loaded = [_load_reference(p, ledger) for p in reference_files(self.dir)]
            # a reference revoked by a reset is not judged against at all
            self._sig, self._refs = sig, [r for r in loaded if r is not None and r.status != bed_refs.REVOKED]
        return self._refs


def _mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _sibling(meta_path: Path, ext: str) -> Path:
    """`plate-z200.0.json` -> `plate-z200.0<ext>` (the stem holds a dot: no with_suffix)."""
    return meta_path.with_name(meta_path.name[: -len(".json")] + ext)


def _load_reference(meta_path: Path, ledger: bed_refs.Ledger) -> Reference | None:
    import cv2

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        jpeg = _sibling(meta_path, ".jpg").read_bytes()
        image = decode_small(jpeg)
        if not isinstance(meta.get("id"), str):  # a legacy record is identified by its picture
            meta = {**meta, "id": bed_refs.reference_id(jpeg)}
        verdict = bed_refs.assess(meta, ledger, bed_refs.LiveIdentity(ledger.printer))
        if verdict.status == bed_refs.VALID and (swapped := bed_refs.picture_problem(meta, jpeg)):
            verdict = replace(verdict, status=bed_refs.INVALID, reasons=(swapped,))  # the picture is not the validated one
        vol = cv2.imread(str(_sibling(meta_path, ".volume.png")), cv2.IMREAD_GRAYSCALE)
        surf = cv2.imread(str(_sibling(meta_path, ".surface.png")), cv2.IMREAD_GRAYSCALE)
        if vol is None or surf is None:
            raise ValueError("mask missing")
        if vol.shape != image.shape[:2] or surf.shape != image.shape[:2]:
            raise ValueError(f"masks {vol.shape}/{surf.shape} do not match the frame {image.shape[:2]}")
        return Reference(str(meta["kind"]), None if meta.get("z") is None else float(meta["z"]),
                         float(meta.get("ts", 0)), str(meta.get("roi_source", "")), image, vol > 0, surf > 0,
                         meta_path, _meta_light(meta), str(meta.get("plate") or bed_refs.DEFAULT_PLATE),
                         verdict.id, verdict.status, verdict.reasons, verdict.generation, meta)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _log(f"skipping reference {meta_path}: {exc}")
        return None


def _meta_light(meta: dict[str, Any]) -> str:
    light = meta.get("light")
    return light if isinstance(light, str) and light in bed_refs.LIGHT_STATES else bed_refs.LIGHT_UNKNOWN


def nearest(refs: list[Reference], kind: str, z: float | None, match: ZMatch, light: str | None = None,
            plate: str | None = None) -> Reference | None:
    """The reference of `kind` that stands for Z `z`: of the frame's plate type and light state first (bed_refs.rank),
    then the nearest Z, then the newest. Another light state or plate type is a fallback the verdict says so."""
    cands = [r for r in refs if r.kind == kind and match(r.z, z)]
    return min(cands, key=lambda r: (*bed_refs.rank(r.plate, r.light, plate, light), abs((r.z or 0) - (z or 0)),
                                     -r.ts)) if cands else None


def _fz(z: float | None) -> str:
    return "?" if z is None else f"{z:.1f}"


# ---- the classifier -------------------------------------------------------------------------

@dataclass
class Verdict:
    bed: str
    plate: str
    reason: str
    metrics: dict[str, float] = field(default_factory=dict)
    changed: Any = None          # bool mask of the changed pixels (evidence), or None
    roi: Any = None              # bool mask of the bed ROI (evidence), or None
    info: dict[str, Any] = field(default_factory=dict)  # `reference` (which one, its age), `reference_light_mismatch`


def _judge_plate(img: np.ndarray, plate_ref: Reference | None, noplate_ref: Reference | None,
                 z: float | None, th: Thresholds, norm: bool = False) -> tuple[str, str, dict[str, float]]:
    base = plate_ref or noplate_ref
    assert base is not None
    cover = float(base.surface.mean())
    if cover < th.surface_min:
        return UNKNOWN, f"plate not judged: the bed surface is out of view at Z {_fz(z)} ({cover:.1%} of the frame)", {}
    if plate_ref is not None and noplate_ref is not None:
        ds = difference(plate_ref.image, img, plate_ref.surface, th.level, norm=norm).frac
        dn = difference(noplate_ref.image, img, noplate_ref.surface, th.level, norm=norm).frac
        if abs(ds - dn) < th.plate_tie:  # equally far from both: a human must look
            return UNKNOWN, (f"plate unclear: bed surface {ds:.0%} off the with-plate reference, "
                             f"{dn:.0%} off the bare-bed one"), {"surface_vs_plate": ds, "surface_vs_noplate": dn}
        plate = MISSING if dn < ds else PRESENT
        return plate, (f"bed surface {ds:.0%} off the with-plate reference, {dn:.0%} off the bare-bed one"), \
            {"surface_vs_plate": ds, "surface_vs_noplate": dn}
    if plate_ref is not None:
        ds = difference(plate_ref.image, img, plate_ref.surface, th.level, norm=norm).frac
        if ds >= th.plate_missing_min:
            return MISSING, (f"{ds:.0%} of the bed surface differs from the with-plate reference "
                             "(plate off, or the bed covered)"), {"surface_vs_plate": ds}
        return PRESENT, f"bed surface {ds:.0%} off the with-plate reference", {"surface_vs_plate": ds}
    assert noplate_ref is not None
    dn = difference(noplate_ref.image, img, noplate_ref.surface, th.level, norm=norm).frac
    if dn >= th.plate_missing_min:
        return PRESENT, (f"{dn:.0%} of the bed surface differs from the bare-bed reference "
                         "(plate on, or the bed covered)"), {"surface_vs_noplate": dn}
    return MISSING, f"bed surface matches the bare-bed reference ({dn:.0%} off)", {"surface_vs_noplate": dn}


def _objects_verdict(d: Diff, blob_px: float, ref: Reference, plate_info: tuple[str, str, dict[str, float]],
                     inner: np.ndarray, in_view: float | None, z: float | None, printer: str,
                     th: Thresholds) -> Verdict:
    """clear | occupied | unknown from the changed region against the empty-bed reference (see Thresholds)."""
    plate, plate_why, metrics = plate_info
    seen = (f"{d.frac:.1%} of the bed view differs from the empty-bed reference "
            f"(largest region {blob_px:.0f} px of {PROC_W}-px frame)")
    low_view = in_view is not None and in_view < th.low_view
    if in_view is not None:
        metrics["bed_in_view"] = in_view
        if low_view:  # e.g. the U1 at Z 200: the front of the bed and what stands tall
            seen += f"; the camera sees {in_view:.0%} of the bed at this Z, low parts at the back may not show"
    # at a low view most of the ROI is the machine and the room behind the bed (a window, a moved cable): a
    # region has to be big to count there, a small one stays unknown instead of failing a start gate
    blob_min = th.occupied_blob_low_px if low_view else th.occupied_blob_px
    if blob_px >= blob_min or d.frac >= th.occupied_min:
        return Verdict(OCCUPIED, plate, f"{seen}; {plate_why}", metrics, d.mask, inner)
    if blob_px < th.clear_blob_px and d.frac <= th.clear_max:
        return Verdict(CLEAR, plate, f"{seen}; {plate_why}", metrics, d.mask, inner)
    seen = f"{seen}: a small part, a shadow or the room behind the bed? look at the frame"
    if low_view:
        seen += (f"; the bed itself is mostly out of view at Z {_fz(z)}: "
                 f"`3d printer bed check {printer}` looks from a better Z")
    if ref.ts > 0:
        seen += (f"; the reference is {(time.time() - ref.ts) / 86400:.0f} days old "
                 f"(`3d printer bed reference {printer} --capture` takes a new one)")
    return Verdict(UNKNOWN, plate, f"{seen}; {plate_why}", metrics, d.mask, inner)


def _select_refs(img: np.ndarray, refs: list[Reference], z: float | None, printer: str, match: ZMatch,
                 ctx: bed_refs.JudgeContext | None = None) -> tuple[Reference | None, Reference | None, Verdict | None]:
    light, plate = (ctx.light, ctx.plate) if ctx is not None else (None, None)
    plate_ref = nearest(refs, "plate", z, match, light, plate)
    noplate_ref = nearest(refs, "noplate", z, match, light, plate)
    if plate_ref is not None and noplate_ref is not None and noplate_ref.image.shape != plate_ref.image.shape:
        noplate_ref = None  # taken at another resolution: judge against the with-plate one only
    if plate_ref is None and noplate_ref is None:
        have = ", ".join(f"{r.kind} at Z {_fz(r.z)}" for r in refs) or "none"
        return None, None, Verdict(UNKNOWN, UNKNOWN, f"no empty-bed reference at Z {_fz(z)} (have: {have}); with the bed "
                                   f"clear and the plate on: 3d printer bed reference {printer} --capture")
    base = plate_ref or noplate_ref
    assert base is not None
    if img.shape != base.image.shape:
        return None, None, Verdict(UNKNOWN, UNKNOWN, f"frame is {img.shape[1]}x{img.shape[0]} but the reference "
                                   f"{base.path.name} is {base.image.shape[1]}x{base.image.shape[0]} (camera changed?): "
                                   f"capture it again: 3d printer bed reference {printer} --capture")
    return plate_ref, noplate_ref, None


def _light_stats(base: Reference, img: np.ndarray, th: Thresholds,
                 ctx: bed_refs.JudgeContext | None) -> LightStats | None:
    """bed_norm.LightStats of the frame against the reference's bed ROI (a known difference of the light
    states counts as a mismatch whatever the pixels say), or None when `light_norm` is off."""
    if not th.light_norm:
        return None
    import bed_norm

    differs = ctx is not None and bed_refs.light_differs(base.light, ctx.light)
    return bed_norm.light_stats(base.image, img, base.volume, differs)


def _vet_reference(v: Verdict, ref: Reference, ctx: bed_refs.JudgeContext | None, printer: str) -> Verdict:
    """Say which reference the verdict stands on (`info`: its age, plate type, light) and whether it was taken
    in another light (`reference_light_mismatch`, judged by colour and texture). An `occupied` against a reference
    that is stale or of another plate type is `unknown`, never `occupied`, with the command that takes a new one."""
    if ctx is None:
        return v
    mismatch = bed_refs.light_differs(ref.light, ctx.light)
    ref_info = bed_refs.describe(ref.ts, ref.light, ref.plate, ref.path, ctx, ref.assessment, ref.z)
    info: dict[str, Any] = {"reference": ref_info, "reference_light_mismatch": mismatch}
    reason = v.reason
    if mismatch:
        reason += (f"; reference_light_mismatch: the reference was taken with the light {ref.light}, this frame with "
                   f"it {ctx.light}")
    why = bed_refs.unfit_reason(ref_info, ctx, printer) if v.bed == OCCUPIED else None
    if why is None:
        return replace(v, reason=reason, info=info)
    return replace(v, bed=UNKNOWN, reason=f"{reason}; not `occupied`: {why}", info=info,
                   metrics={**v.metrics, "reference_unfit": 1.0})


def _under_light_change(plain: Verdict, normed: Verdict, stats: LightStats, in_view: float | None, th: Thresholds,
                        printer: str) -> Verdict:
    """The verdict when the light differs from the reference's. `plain` is the colour difference alone,
    `normed` needs colour AND texture (bed_norm.py). What both channels show is a part (`normed` occupied);
    pixels only the colour difference flags are the light, so `plain` occupied without `normed` is unknown, never
    occupied. `normed` may call the bed clear where `plain` could not, but not at a low view (most of the ROI
    is the room there: see `_objects_verdict`)."""
    note = f"light differs from the reference ({stats.why}): judged by colour and texture"
    low_view = in_view is not None and in_view < th.low_view
    light = {"light_ratio": stats.ratio, "light_mismatch": 1.0}
    if plain.bed == CLEAR:
        return replace(plain, metrics={**plain.metrics, **light})
    if normed.bed == OCCUPIED or (normed.bed == CLEAR and not low_view):
        return replace(normed, reason=f"{normed.reason}; {note}", metrics={**normed.metrics, **light})
    if plain.bed == UNKNOWN:
        return replace(plain, reason=f"{plain.reason}; {note}", metrics={**plain.metrics, **light})
    changed = plain.metrics.get("changed", 0.0)
    return replace(normed, bed=UNKNOWN, metrics={**normed.metrics, **light, "plain_changed": changed},
                   reason=(f"{changed:.1%} of the bed view differs by colour but the texture did not change: the "
                           f"light, not a part ({stats.why}); {normed.reason}; look at the frame or "
                           f"`3d printer bed check {printer}`"))


def _judge_objects(img: np.ndarray, ref: Reference, inner: np.ndarray, plate_info: tuple[str, str, dict[str, float]],
                   where: tuple[float | None, float | None, str], th: Thresholds,
                   stats: LightStats | None) -> Verdict:
    """The objects verdict of `img` against `ref`; with a light change also the normalised one, combined."""
    in_view, z, printer = where
    plate, plate_why, plate_metrics = plate_info

    def once(norm: bool) -> Verdict:
        d = difference(ref.image, img, inner, th.level, th.detrend_px, th.shift_px, th.open_px, norm)
        blob_px = d.blob * int(inner.sum())
        metrics = {**plate_metrics, "changed": d.frac, "blob": d.blob, "blob_px": blob_px}
        return _objects_verdict(d, blob_px, ref, (plate, plate_why, metrics), inner, in_view, z, printer, th)

    plain = once(False)
    if stats is None or not stats.mismatch:
        return plain
    return _under_light_change(plain, once(True), stats, in_view, th, printer)


def distrust(ref: Reference, ctx: bed_refs.JudgeContext | None = None) -> str | None:
    """Why a verdict must not stand on this reference (None: it may). Only a `valid` reference (bed_refs.assess:
    validated picture, honest empty-bed provenance, not revoked), not older than the age limit and of the plate type
    in use (`ctx`), taken in a KNOWN light can establish a clear bed, a plate or a missing one; the pixels of any other
    are diagnostics, never a verdict."""
    if ref.status != bed_refs.VALID:
        return f"{ref.status}: {'; '.join(ref.reasons)}"
    if ctx is not None:
        age = bed_refs.age_days(ref.ts, ctx.now)
        if age is not None and ctx.max_age_days is not None and age > ctx.max_age_days:
            return f"{bed_refs.STALE}: {age:.0f} days old (limit {ctx.max_age_days:g})"
        if ref.plate != ctx.plate:
            return f"{bed_refs.INCOMPATIBLE}: taken with plate type {ref.plate}, the printer uses {ctx.plate}"
    if ref.light == bed_refs.LIGHT_UNKNOWN:
        return "unknown light: the light was never verified when it was taken"
    return None


def classify(img: np.ndarray, refs: list[Reference], z: float | None, printer: str,
             th: Thresholds = TH, match: ZMatch | None = None, ctx: bed_refs.JudgeContext | None = None) -> Verdict:
    """The bed verdict of `img` against the references. Only trusted references (`distrust`) are judged against; where
    only untrusted ones stand for this Z the answer is UNKNOWN with why and the command that takes a valid one, and
    what their pixels would say stays in `info.provisional` as a diagnostic."""
    match = match or ZMatch()
    trusted = [r for r in refs if distrust(r, ctx) is None]
    untrusted = [r for r in refs if distrust(r, ctx) is not None]
    if not untrusted or any(match(r.z, z) for r in trusted):
        return _classify(img, trusted, z, printer, th, match, ctx)
    here = [r for r in untrusted if match(r.z, z)]
    if not here:
        return _classify(img, trusted, z, printer, th, match, ctx)
    return _untrusted_here(img, here, z, printer, th, match, ctx)


def _untrusted_here(img: np.ndarray, here: list[Reference], z: float | None, printer: str,
                    th: Thresholds, match: ZMatch, ctx: bed_refs.JudgeContext | None) -> Verdict:
    """UNKNOWN for a Z only untrusted references stand for; their pixels stay a diagnostic (`info.provisional`)."""
    prov = _classify(img, here, z, printer, th, match, ctx)
    ref = min(here, key=lambda r: (r.kind != "plate", abs((r.z or 0) - (z or 0)), -r.ts))
    why = "; ".join(sorted({f"{r.path.name}: {distrust(r, ctx)}" for r in here}))
    reason = (f"no trustworthy empty-bed reference at Z {_fz(z)} ({why}); a clear bed, the plate and a missing part "
              f"are not judged against it: take a valid lit one with the bed clear: {bed_refs.fix_command(printer, z)} "
              f"(or replace it with the best view and the light on: `{bed_refs.refresh_command(printer)}`)")
    info = {"reference": bed_refs.describe(ref.ts, ref.light, ref.plate, ref.path,
                                           ctx or bed_refs.JudgeContext(), ref.assessment, ref.z),
            "provisional": {"bed": prov.bed, "plate": prov.plate, "reason": prov.reason, "diagnostic_only": True}}
    return Verdict(UNKNOWN, UNKNOWN, reason, dict(prov.metrics), prov.changed, prov.roi, info)




def _classify(img: np.ndarray, refs: list[Reference], z: float | None, printer: str,
              th: Thresholds, match: ZMatch, ctx: bed_refs.JudgeContext | None) -> Verdict:
    import cv2
    import numpy as np

    match = match or ZMatch()
    hidden = out_of_view(match, z, th)
    if hidden is not None:  # before the references: no reference can show what the camera cannot see
        return Verdict(UNKNOWN, UNKNOWN, f"{hidden}: the camera cannot tell whether it is clear",
                       {"bed_in_view": match.in_view(z) or 0.0})
    plate_ref, noplate_ref, early = _select_refs(img, refs, z, printer, match, ctx)
    if early is not None:
        return early
    base = plate_ref or noplate_ref
    assert base is not None
    stats = _light_stats(base, img, th, ctx)
    plate, plate_why, metrics = _judge_plate(img, plate_ref, noplate_ref, z, th, stats is not None and stats.mismatch)
    ref = noplate_ref if plate == MISSING else plate_ref
    if ref is None:
        why = ("plate missing and no bare-bed reference to judge objects against" if plate == MISSING
               else "only a bare-bed (--no-plate) reference at this Z")
        return Verdict(UNKNOWN, plate, f"{why}; {plate_why}", metrics)
    # the outer band of the ROI is where a slightly different plate edge or a detrend border
    # shows up; parts are judged inside it
    inner = cv2.erode(ref.volume.astype(np.uint8), np.ones((2 * th.edge_px + 1,) * 2, np.uint8)) > 0
    if inner.sum() < 100:  # a degenerate ROI inspects nothing: never call that clear
        return Verdict(UNKNOWN, plate, f"the bed ROI of {ref.path.name} is empty or tiny ({int(inner.sum())} px): "
                       f"fix watch.bed.roi and capture the reference again; {plate_why}", metrics)
    v = _judge_objects(img, ref, inner, (plate, plate_why, metrics), (match.in_view(z), z, printer), th, stats)
    return _vet_reference(v, ref, ctx, printer)


def occupied_confident(v: Verdict, th: Thresholds, view_min: float) -> bool:
    """Is this `occupied` one a start gate may FAIL on? A changed region of the normal occupied size (blob
    `occupied_blob_px` or `occupied_min` of the ROI: not the lenient low-view size) seen with at least
    `view_min` (watch.bed.auto_view_min) of the plate in the frame. At a poor view most of the ROI is the
    machine and the room behind the bed, so the same pixels are a suspicion, not a finding."""
    m = v.metrics
    big = m.get("blob_px", 0.0) >= th.occupied_blob_px or m.get("changed", 0.0) >= th.occupied_min
    return v.bed == OCCUPIED and big and m.get("bed_in_view", 1.0) >= view_min  # no calibration: the ROI is the view


# ---- the change gate ------------------------------------------------------------------------

class Monitor:
    """Decides WHEN to classify: after a change has settled, and once at start (pure: feed
    frames, get a Verdict or None; `classified` counts classifier runs)."""

    def __init__(self, classify_fn: Callable[[Any, float | None], Verdict], th: Thresholds = TH,
                 z_tol: float = 0.5) -> None:
        self.classify_fn = classify_fn
        self.th = th
        self.z_tol = z_tol
        self.prev: Any = None
        self.z: float | None = None
        self.static = 0
        self.dirty = True
        self.classified = 0

    def reset(self) -> None:
        """The printer is printing: forget the scene, judge again after the job."""
        self.prev, self.static, self.dirty = None, 0, True

    def invalidate(self) -> None:
        """References changed: judge again at the next settled frame."""
        self.dirty = True

    def feed(self, img: np.ndarray, z: float | None, roi: Any = None) -> Verdict | None:
        import numpy as np

        moved_z = (z is None) != (self.z is None) or (z is not None and self.z is not None
                                                      and abs(z - self.z) > self.z_tol)
        if self.prev is None or self.prev.shape != img.shape or moved_z:
            changed = True
        else:
            mask = roi if roi is not None and roi.shape == img.shape[:2] else np.ones(img.shape[:2], bool)
            changed = difference(self.prev, img, mask, self.th.level).frac >= self.th.change_min
        self.prev, self.z = img, z
        if changed:
            self.static, self.dirty = 0, True
            return None
        self.static += 1
        if self.dirty and self.static >= self.th.settle_frames:
            self.dirty = False
            self.classified += 1
            return self.classify_fn(img, z)
        return None


# ---- printer + camera -----------------------------------------------------------------------

def read_printer(device: Device) -> tuple[str, float | None]:
    """(normalized state, toolhead Z) — one read-only Moonraker query."""
    from printer_ops.base import UNKNOWN as STATE_UNKNOWN
    from printer_ops.base import PrinterCommError, http_json
    from printer_ops.moonraker import _STATE

    url = (f"http://{device.host}:{device.port}/printer/objects/query"
           "?print_stats=state&toolhead=position&webhooks=state")
    try:
        body = http_json("GET", url, timeout=10.0)
    except (OSError, ValueError) as exc:
        raise PrinterCommError(f"{device.name}: printer state unreadable: {exc}", command="printer bed") from exc
    status = (body.get("result") or {}).get("status") if isinstance(body, dict) else None
    if not isinstance(status, dict):
        raise PrinterCommError(f"{device.name}: no status in {str(body)[:200]}", command="printer bed")
    if (status.get("webhooks") or {}).get("state", "ready") != "ready":
        return STATE_UNKNOWN, None
    raw = str((status.get("print_stats") or {}).get("state", ""))
    pos = (status.get("toolhead") or {}).get("position")
    z = float(pos[2]) if isinstance(pos, list) and len(pos) > 2 and isinstance(pos[2], (int, float)) else None
    if z is not None and not math.isfinite(z):
        z = None  # a NaN Z would slip past every `z < min` guard
    return _STATE.get(raw, STATE_UNKNOWN), z


def camera_for(device: Device, cfg: BedConfig | None = None) -> Any:
    """The snapshot source of the bed check: `watch.bed.camera` (a URL) when set, else the same one as
    `3d printer vision` (printer_ops.camera: `watch.vision.camera`, else the printer model's default camera);
    a printer without one is refused."""
    from errors import UsageError
    from printer_ops.camera import SNAPSHOT_URL, CameraSpec, open_camera, require_camera

    if device.adapter != "moonraker":
        raise UsageError(f"{device.name}: no camera or Z access for adapter {device.adapter}", command="printer bed",
                         remediation=["The bed check needs a Moonraker printer (adapter: moonraker)."])
    if cfg is not None and cfg.camera is not None:
        return open_camera(device, CameraSpec(SNAPSHOT_URL, cfg.camera, False, (), f"{device.name}.watch.bed.camera"))
    return open_camera(device, require_camera(device, "printer bed"))


def grab(camera: Any) -> bytes:
    camera.keepalive()
    return bytes(camera.grab().jpeg)


# ---- evidence -------------------------------------------------------------------------------

def raw_frame_path(annotated: str) -> Path:
    """Where the untouched camera frame of an evidence image lies (`…-label.jpg` -> `…-label.raw.jpg`)."""
    p = Path(annotated)
    return p.with_name(p.stem + ".raw.jpg")


def save_evidence(printer: str, jpeg: bytes, verdict: Verdict, label: str, now: float, keep: int = 100) -> str:
    """The full frame with the ROI outlined (cyan) and the changed pixels (red); returns the path. The camera
    frame itself is kept next to it (`raw_frame_path`): the 2026-11-04 false "objects on the bed" could not be
    re-judged because only the annotated picture survived."""
    import cv2
    import numpy as np

    out_dir = evidence_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    path = out_dir / f"{printer}-{stamp}-{label}.jpg"
    raw_frame_path(str(path)).write_bytes(jpeg)
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        path.write_bytes(jpeg)
        return str(path)
    h, w = img.shape[:2]
    if verdict.changed is not None:
        red = cv2.resize(verdict.changed.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST) > 0
        img[red] = (0.45 * img[red] + np.array([0, 0, 140])).astype(np.uint8)
    if verdict.roi is not None:
        roi = cv2.resize(verdict.roi.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST)
        contours, _ = cv2.findContours(roi, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(img, contours, -1, (255, 255, 0), max(1, w // 640))
    cv2.putText(img, f"{verdict.bed} / plate {verdict.plate}", (12, 36), cv2.FONT_HERSHEY_SIMPLEX,
                max(0.6, w / 1600), (0, 255, 255), 2)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    path.write_bytes(buf.tobytes() if ok else jpeg)
    own = re.compile(rf"{re.escape(printer)}-\d{{8}}T\d{{6}}Z-")  # not another printer named "{printer}-…"
    annotated = (p for p in out_dir.glob(f"{printer}-*.jpg") if own.match(p.name) and not p.name.endswith(".raw.jpg"))
    for old in sorted(annotated)[:-keep]:
        old.unlink(missing_ok=True)
        raw_frame_path(str(old)).unlink(missing_ok=True)
    return str(path)


# ---- monitor --------------------------------------------------------------------------------

_TEXT = {
    "bed_clear": "{p}: the bed is clear (camera, Z {z}) — the parts were taken off; ready for the next job",
    "bed_occupied": "{p}: objects on the bed (camera, Z {z}): {why}",
    "plate_missing": "{p}: build plate missing? (camera, Z {z}): {why}",
    "plate_present": "{p}: build plate is back on the bed (camera, Z {z})",
    "bed_unknown": "{p}: cannot determine the bed state after the job (camera, Z {z}): {why}",
}


def _emit(out: Any, obj: dict[str, Any]) -> None:
    out.write(json.dumps(obj, default=str) + "\n")
    out.flush()


def _state_doc(printer: str, v: Verdict, z: float | None, now: float, frame: str | None,
               prev: dict[str, Any]) -> dict[str, Any]:
    doc = {k: prev[k] for k in ("last_ack", "ack") if k in prev}
    doc.update(printer=printer, bed=v.bed, plate=v.plate, z=z, ts=now, checked=now, reason=v.reason,
               metrics={k: round(x, 4) for k, x in v.metrics.items()}, frame=frame)
    return doc


@contextmanager
def _flock(path: Path) -> Iterator[None]:
    """Blocking exclusive lock on `path` (created) for the duration of the block."""
    import fcntl

    with open(path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextmanager
def _monitor_lock(name: str) -> Iterator[None]:
    """One bed monitor per printer: a second one (another `printer watch`, a manual `bed
    monitor`) would double the clear ack and overwrite the first one's verdicts."""
    import fcntl

    from errors import UsageError

    path = state_path(name).with_suffix(".monitor.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UsageError(f"{name}: a bed monitor for this printer is already running", command="printer bed",
                             remediation=["`3d printer watch` runs it when watch.bed.enabled is set; "
                                          "read its verdict with `3d printer bed status NAME --max-age 60`."]) from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _touch_checked(name: str, prev: dict[str, Any], now: float, last_write: float) -> float:
    """A new frame shows the scene unchanged since the verdict: still current (at most every 10 s)."""
    if now - last_write >= 10.0 and prev.get("bed") not in (None, PRINTING):
        prev["checked"] = now
        write_state(name, prev)
        return now
    return last_write


def run_monitor(device: Device, cfg: BedConfig, **kw: Any) -> Monitor:
    """The watch child's loop (see CHEAP / OUTPUT above), at most one per printer."""
    with _monitor_lock(device.name):
        return _run_monitor(device, cfg, **kw)


class _Watch:
    """The monitor loop's mutable state: what was last said, the last frame, the last write."""

    def __init__(self, device: Device, cfg: BedConfig, out: Any, ack_fn: Callable[..., tuple[bool, str]],
                 store: RefStore, match: ZMatch, mon: Monitor, prev: dict[str, Any],
                 known_bed: Any, known_plate: Any) -> None:
        self.device, self.cfg, self.out, self.ack_fn = device, cfg, out, ack_fn
        self.name = device.name
        self.store, self.match, self.mon = store, match, mon
        self.prev, self.known_bed, self.known_plate = prev, known_bed, known_plate
        self.refs_sig = store.signature()
        self.last_jpeg = b""
        self.last_img: Any = None
        self.last_write = 0.0
        self.last_err = ""

    def _forget_frame(self) -> None:
        self.mon.reset()
        self.last_jpeg, self.last_img = b"", None

    def _printing(self, state: str, z: float | None, t0: float) -> None:
        if self.known_bed != PRINTING:
            self.known_bed = PRINTING
            self.prev = {**self.prev, "printer": self.name, "bed": PRINTING, "known_bed": PRINTING, "z": z, "ts": t0,
                         "checked": t0, "reason": f"printer is {state}", "frame": None}
            write_state(self.name, self.prev)
            _emit(self.out, {"state": {"bed": PRINTING, "plate": self.known_plate, "z": z}})
        self._forget_frame()

    def acquire(self, t0: float, camera: Any, printer_fn: Callable[[Device], tuple[str, float | None]],
                busy_interval: float) -> tuple[bytes | None, float | None, float]:
        """One frame and the printer's Z, or (None, z, seconds to pause) when there is nothing to judge."""
        from printer_ops.base import PrinterCommError

        z: float | None = None
        try:
            state, z = printer_fn(self.device)
            if state in ACTIVE:
                self._printing(state, z, t0)
                return None, z, busy_interval
            if view_in_progress(self.name, t0):  # an auto view check is moving the bed: its frames are not the bed's state
                self._forget_frame()
                return None, z, max(self.cfg.interval_s, 1.0)
            jpeg = grab(camera)
            self.last_err = ""
        except PrinterCommError as exc:
            if exc.message != self.last_err:
                _log(exc.message)
                self.last_err = exc.message
            return None, z, max(self.cfg.interval_s, 5.0)
        return jpeg, z, 0.0

    def _decode(self, jpeg: bytes) -> None:
        self.last_jpeg = jpeg
        try:
            self.last_img = decode_small(jpeg)
        except ValueError as exc:
            _log(f"{self.name}: {exc}")
            self.last_img = None

    def process(self, jpeg: bytes, z: float | None, clock: Callable[[], float]) -> None:
        sig = self.store.signature()
        if sig != self.refs_sig:
            self.refs_sig = sig
            self.mon.invalidate()
        # identical bytes (a static or frozen snapshot) still count as unchanged frames while a
        # verdict is pending, so the monitor settles; the cached decode keeps that cheap
        jpeg_new = jpeg != self.last_jpeg
        if not (jpeg_new or self.mon.dirty):
            return
        ref = (nearest(self.store.load(), "plate", z, self.match)
               or nearest(self.store.load(), "noplate", z, self.match))
        if jpeg_new:
            self._decode(jpeg)
        img = self.last_img
        verdict = self.mon.feed(img, z, ref.volume if ref is not None else None) if img is not None else None
        now = clock()
        if verdict is not None:
            self._verdict(verdict, jpeg, z, now)
        elif not self.mon.dirty and jpeg_new:
            self.last_write = _touch_checked(self.name, self.prev, now, self.last_write)

    def _verdict(self, verdict: Verdict, jpeg: bytes, z: float | None, now: float) -> None:
        name = self.name
        was_occupied = self.known_bed == OCCUPIED
        kinds = transitions(self.known_bed, self.known_plate, verdict.bed, verdict.plate)
        frame = save_evidence(name, jpeg, verdict, kinds[0] if kinds else verdict.bed, now) if kinds else None
        # bed_unknown (right after a job) also leaves "printing": it is said once per job,
        # and a later clear/occupied verdict is news again
        if verdict.bed in (CLEAR, OCCUPIED) or "bed_unknown" in kinds:
            self.known_bed = verdict.bed
        if verdict.plate in (PRESENT, MISSING):
            self.known_plate = verdict.plate
        self.prev = _state_doc(name, verdict, z, now, frame, self.prev)
        self.prev.update(known_bed=self.known_bed, known_plate=self.known_plate)
        write_state(name, self.prev)
        self.last_write = now
        _log(f"{name}: bed {verdict.bed}, plate {verdict.plate} at Z {_fz(z)}: {verdict.reason}")
        for kind in kinds:
            why = verdict.reason
            _emit(self.out, {"event": {
                "kind": kind, "ts": now, "key": f"{name}:{kind}:{int(now)}",
                "text": _TEXT[kind].format(p=name, z=_fz(z), why=why),
                "data": {"bed": verdict.bed, "plate": verdict.plate, "z": z, "reason": why,
                         "metrics": self.prev["metrics"], "frame": frame}}})
        _emit(self.out, {"state": {"bed": verdict.bed, "plate": verdict.plate, "z": z}})
        # the ack says "the parts were taken off": not on a first-ever clear or right after a job
        if "bed_clear" in kinds and self.cfg.clear_ack is not None and was_occupied:
            self._ack(z, now)

    def _ack(self, z: float | None, now: float) -> None:
        try:
            sent, what = self.ack_fn(self.device, self.cfg.clear_ack, z=z, last_ack=self.prev.get("last_ack"), now=now)
        except Exception as exc:  # a failed ack never stops the monitor
            sent, what = False, f"failed: {exc}"
        _log(f"{self.name}: clear ack {what}")
        self.prev["ack"] = what
        if sent:
            self.prev["last_ack"] = now
        write_state(self.name, self.prev)


def _run_monitor(device: Device, cfg: BedConfig, *, duration: float | None = None, out: Any = sys.stdout,
                camera: Any = None, printer_fn: Callable[[Device], tuple[str, float | None]] = read_printer,
                ack_fn: Callable[..., tuple[bool, str]] = clear_ack, th: Thresholds | None = None,
                clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                busy_interval: float = 10.0) -> Monitor:
    name = device.name
    th = thresholds_for(cfg) if th is None else th
    camera = camera if camera is not None else camera_for(device, cfg)
    store = RefStore(name)
    prev = read_state(name) or {}
    known_bed, known_plate = prev.get("known_bed", prev.get("bed")), prev.get("known_plate", prev.get("plate"))
    match = z_match(device, cfg)
    def judge(img: np.ndarray, z: float | None) -> Verdict:
        ctx = bed_refs.JudgeContext(plate=cfg.plate, max_age_days=cfg.reference_max_age_days, now=clock())
        return classify(img, store.load(), z, name, th, match, ctx)

    mon = Monitor(judge, th, cfg.z_tol_mm)
    w = _Watch(device, cfg, out, ack_fn, store, match, mon, prev, known_bed, known_plate)
    end = None if duration is None else clock() + duration
    _log(f"{name}: watching the bed every {cfg.interval_s:g} s while the printer is not printing "
         f"(references: {store.dir}; last verdict: {prev.get('bed', 'none')})")
    while end is None or clock() < end:
        t0 = clock()
        jpeg, z, pause = w.acquire(t0, camera, printer_fn, busy_interval)
        if jpeg is None:
            sleep(pause)
            continue
        w.process(jpeg, z, clock)
        # byte-identical frames never refresh `checked`: a frozen camera must age out of --max-age
        sleep(max(0.0, cfg.interval_s - (clock() - t0)))
    return mon


# ---- one-shot status and references ---------------------------------------------------------

FROZEN_CHECK_S = 6.0  # one_shot waits this long for a new frame (the U1 rewrites monitor.jpg every ~4 s)


def one_shot(device: Device, cfg: BedConfig, *, max_age: float | None, camera: Any = None,
             printer_fn: Callable[[Device], tuple[str, float | None]] = read_printer,
             th: Thresholds | None = None, now: float | None = None,
             sleep: Callable[[float], None] = time.sleep,
             before_frame: Callable[[], object] | None = None,
             light_state: Callable[[], str] | None = None) -> dict[str, Any]:
    """The bed now: the monitor's last verdict when it is fresher than `max_age` at this Z,
    else one fresh camera frame classified here (never written to the monitor's state).
    `before_frame` runs right before the first camera grab of a fresh judgement (the light, status_view);
    `light_state` then says whether the frame is lit (`on` / `off` / `unknown`, bed_refs.light_state): the
    reference of that light state is preferred and another one is marked `reference_light_mismatch`."""
    th = thresholds_for(cfg) if th is None else th
    now = time.time() if now is None else now
    state, z = printer_fn(device)
    if state in ACTIVE:
        return {"printer": device.name, "bed": PRINTING, "plate": UNKNOWN, "z": z, "source": "printer",
                "age_s": 0.0, "frame": None,
                "reason": f"{state}: bed not moved, view not judged (the camera is not asked): the bed belongs to the job"}
    last = read_state(device.name)
    match = z_match(device, cfg)
    if (max_age is not None and last and isinstance(last.get("checked"), (int, float))
            and now - float(last["checked"]) <= max_age and last.get("bed") not in (None, PRINTING)
            and isinstance(last.get("z"), (int, float)) and match(float(last["z"]), z)):
        return {**last, "source": "watch", "age_s": round(now - float(last["checked"]), 1)}
    if before_frame is not None:
        before_frame()
    jpeg, frozen = _fresh_frame(device, camera, sleep, cfg)
    img = _decode_frame(device, jpeg)
    ctx = bed_refs.JudgeContext(bed_refs.LIGHT_UNKNOWN if light_state is None else light_state(), cfg.plate,
                                cfg.reference_max_age_days, now)
    v = classify(img, RefStore(device.name).load(), z, device.name, th, match, ctx)
    # a possibly stale frame may still show parts or a missing plate (a FAIL), never a clear bed
    if frozen and v.bed == CLEAR:
        v = Verdict(UNKNOWN, v.plate if v.plate == MISSING else UNKNOWN,
                    f"the camera returned the same frame over {FROZEN_CHECK_S:g} s: frozen camera? "
                    f"(`3d printer vision NAME --once` to check); the stale frame looked clear", v.metrics,
                    v.changed, v.roi, v.info)
    frame = save_evidence(device.name, jpeg, v, f"status-{v.bed}", now)
    return {"printer": device.name, "bed": v.bed, "plate": v.plate, "z": z, "source": "camera now", "age_s": 0.0,
            "reason": v.reason, "metrics": {k: round(x, 4) for k, x in v.metrics.items()}, "frame": frame,
            "raw_frame": str(raw_frame_path(frame)), "occupied_confident": occupied_confident(v, th, cfg.auto_view_min),
            **v.info}


def _fresh_frame(device: Device, camera: Any, sleep: Callable[[float], None],
                 cfg: BedConfig | None = None) -> tuple[bytes, bool]:
    """(a fresh camera frame, whether the camera looks frozen): a live camera never repeats a frame byte for
    byte, so the same frame over FROZEN_CHECK_S seconds is a frozen one (the newer frame is the one judged)."""
    camera = camera if camera is not None else camera_for(device, cfg)
    first = jpeg = grab(camera)
    waited = 0.0
    while jpeg == first and waited < FROZEN_CHECK_S:
        sleep(1.0)
        waited += 1.0
        jpeg = grab(camera)
    return jpeg, jpeg == first


def _decode_frame(device: Device, jpeg: bytes) -> np.ndarray:
    try:
        return decode_small(jpeg)
    except ValueError as exc:
        from printer_ops.base import PrinterCommError

        raise PrinterCommError(f"{device.name}: camera frame unusable: {exc}", command="printer bed") from exc


def status_view(device: Device, cfg: BedConfig, *, mode: str = "auto", max_age: float | None = None,
                part_height: float | None = None, adapter: Any = None, camera: Any = None,
                th: Thresholds | None = None, now: float | None = None,
                sleep: Callable[[float], None] = time.sleep, settle_s: float | None = None) -> dict[str, Any]:
    """`one_shot`, preceded by the auto view (lib/bed_view.py): when the camera sees less of the plate at
    the current Z than `watch.bed.auto_view_min` and the printer is idle, the bed is moved in Z to the best
    inspection Z, a fresh frame is judged there and the bed is put back. `mode`: auto (watch.bed.auto_view
    decides) | force (--best-view) | never (--no-move). The verdict gains `view` (what was done and why)."""
    import bed_view
    from printer_ops import make_adapter

    adapter = adapter if adapter is not None else make_adapter(device, timeout=10.0)
    camera = camera if camera is not None else camera_for(device, cfg)
    match = z_match(device, cfg)
    refs = RefStore(device.name).load()

    def printer_fn(_: Device) -> tuple[str, float | None]:
        m = bed_view.read_motion(adapter)
        return m.state, m.z

    light = LightSession(adapter, cfg.light, note="the bed check", blocked=write_block(device), sleep=sleep)

    from printer_ops.reference_conditions import CaptureGuard, observed_frame

    guard = CaptureGuard(adapter, cfg.reference_park_xy)

    def judge(age: float | None) -> dict[str, Any]:
        result = observed_frame(guard, lambda: one_shot(device, cfg, max_age=age, camera=camera, printer_fn=printer_fn, th=th, now=now, sleep=sleep,
                        before_frame=light.on, light_state=lambda: bed_refs.light_state(light.report.to_dict())))
        light.verify()
        return result

    def view(z: float) -> float | None:
        return match.picker_view(z)

    with light:  # the light is back as it was found after the bed is back (restore order: Z, then light)
        if max_age is None:  # a fresh frame is certain: the settle overlaps the Z move
            light.on()
        verdict = bed_view.auto_view(device, cfg, mode=mode, adapter=adapter, judge=judge, view=view,
                                     ref_zs=[r.z for r in refs if r.z is not None], stands=match, max_age=max_age,
                                     part_height_mm=part_height, sleep=sleep,
                                     settle_s=AUTO_VIEW_SETTLE_S if settle_s is None else settle_s)
    verdict["light"] = light.report.to_dict()
    if cfg.auto_reference:
        import bed_refresh

        verdict["auto_reference"] = bed_refresh.auto_refresh(device, cfg, verdict, now=now)
    return verdict


def check_result(v: dict[str, Any], expect: str | None) -> tuple[str, bool]:
    """(`empty` | `objects` | `unknown` | `out-of-view` | `busy`, or with expect=`part` `part-present` |
    `part-gone`; whether it is what was expected) of a bed verdict. `objects` and `part-present` are the same
    pixels read with different intent: after a print the parts standing on the bed are expected."""
    bed = v.get("bed")
    if bed == PRINTING:
        result = "busy"
    elif bed == CLEAR:
        result = "part-gone" if expect == "part" else "empty"
    elif bed == OCCUPIED:
        result = "part-present" if expect == "part" else "objects"
    elif str(v.get("reason", "")).startswith("the bed is out of the camera's view"):
        result = "out-of-view"
    else:
        result = UNKNOWN
    wanted = {None: None, "empty": "empty", "part": "part-present"}[expect]
    definite = result in ("empty", "objects", "part-present", "part-gone")
    return result, definite and (wanted is None or result == wanted)


def check_view(device: Device, cfg: BedConfig, *, mode: str = "force", expect: str | None = None,
               part_height: float | None = None, adapter: Any = None, camera: Any = None,
               th: Thresholds | None = None, now: float | None = None,
               sleep: Callable[[float], None] = time.sleep, settle_s: float | None = None) -> dict[str, Any]:
    """`3d printer bed check`: a FRESH frame of the bed judged from the best view (`status_view` with
    mode force: the idle bed is moved in Z to where the camera sees the plate and put back; `never`:
    --no-move), in the words of the check: result, the changed share of the bed view (`fraction`), the
    annotated evidence frame and the camera frame it came from."""
    v = status_view(device, cfg, mode=mode, max_age=None, part_height=part_height, adapter=adapter, camera=camera,
                    th=th, now=now, sleep=sleep, settle_s=settle_s)
    result, ok = check_result(v, expect)
    metrics = v.get("metrics") or {}
    return {**v, "result": result, "expect": expect, "ok": ok, "fraction": metrics.get("changed"),
            "blob_px": metrics.get("blob_px"), "bed_in_view": metrics.get("bed_in_view")}


def capture_reference_best_view(device: Device, cfg: BedConfig, *, plate: bool, part_height: float | None = None,
                                adapter: Any = None, camera: Any = None, now: float | None = None,
                                sleep: Callable[[float], None] = time.sleep,
                                settle_s: float | None = None, confirm_empty: str | None = None) -> dict[str, Any]:
    """`3d printer bed reference --capture --best-view`: the bed is moved in Z (the same guarded Z-only
    move as `check`) to where the camera sees the plate, the empty bed is stored as the reference THERE
    with the printer's light on (restored after the bed is back; `light` in the result says what happened),
    and the bed is put back. No reference has to stand at that Z yet. The caller asserts the plate is empty."""
    import bed_view
    from printer_ops import make_adapter

    adapter = adapter if adapter is not None else make_adapter(device, timeout=10.0)
    from printer_ops.reference_conditions import CaptureGuard

    guard = CaptureGuard(adapter, cfg.reference_park_xy)
    guard.sample()  # fail before light or motion when head-away/idle/homing cannot be proven
    camera = camera if camera is not None else camera_for(device, cfg)
    match = z_match(device, cfg)
    light = LightSession(adapter, cfg.light, note="the reference frame", blocked=write_block(device), sleep=sleep)

    def printer_fn(_: Device) -> tuple[str, float | None]:
        m = bed_view.read_motion(adapter)
        return m.state, m.z

    def take(_: float | None) -> dict[str, Any]:
        return capture_reference(device, cfg, plate=plate, camera=camera, printer_fn=printer_fn, now=now,
                                 before_frame=light.on, light_check=light.checked_report,
                                 provenance=bed_refs.provenance("operator-capture", "capture"),
                                 assumed=confirm_empty, capture_guard=guard)

    def view(z: float) -> float | None:
        return match.picker_view(z)

    with light:
        light.on()  # before the move: the settle overlaps the Z travel
        ref = bed_view.auto_view(device, cfg, mode="force", adapter=adapter, judge=take, view=view, ref_zs=[],
                                 stands=match, part_height_mm=part_height, sleep=sleep, need_reference=False,
                                 settle_s=AUTO_VIEW_SETTLE_S if settle_s is None else settle_s)
    ref["light"] = light.report.to_dict()
    return ref


def _reference_frame(device: Device, camera: Any, printer_fn: Callable[[Device], tuple[str, float | None]],
                     frame: bytes | None, frame_z: float | None,
                     before_frame: Callable[[], object] | None = None,
                     cfg: BedConfig | None = None) -> tuple[float, bytes]:
    from errors import UsageError

    if frame is not None:
        if frame_z is None or not math.isfinite(frame_z):
            raise UsageError("a reference from a file needs the Z it was taken at (--z, a finite number)",
                             command="printer bed")
        return frame_z, frame
    state, z = printer_fn(device)
    if state not in QUIET_STATES:
        raise UsageError(f"{device.name} is {state}: a reference needs the empty bed of an idle printer",
                         command="printer bed",
                         remediation=["Capture when `3d printer status` shows idle, complete or cancelled."])
    if z is None:
        raise UsageError(f"{device.name}: toolhead Z unknown (Klipper not ready?)", command="printer bed",
                         remediation=["Retry when `3d printer status` reads the printer."])
    if before_frame is not None:
        before_frame()
    jpeg, frozen = _fresh_frame(device, camera, time.sleep, cfg)
    if frozen:
        raise UsageError("reference camera returned a frozen frame; nothing accepted", command="printer bed")
    return z, jpeg


def capture_reference(device: Device, cfg: BedConfig, *, plate: bool, camera: Any = None,
                      printer_fn: Callable[[Device], tuple[str, float | None]] = read_printer,
                      now: float | None = None, frame: bytes | None = None,
                      frame_z: float | None = None, before_frame: Callable[[], object] | None = None,
                      light_state: Callable[[], str] | None = None, assumed: str | None = None,
                      light_check: Callable[[], Mapping[str, Any] | None] | None = None,
                      provenance: Mapping[str, Any] | None = None, z_source: str | None = None,
                      batch: str | None = None, capture_guard: Any = None,
                      capture_conditions: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Store the current camera frame (or `frame`, a saved JPEG of the empty bed taken at gcode
    Z `frame_z`, e.g. an earlier snapshot) as the printer's reference at that Z, for the printer's plate type
    (`watch.bed.plate`) and the light state of the frame (`light_state()` after `before_frame` ran; unknown
    for a saved frame). It replaces the reference of the same kind, plate type, light state and view.
    `before_frame` runs right before the camera is asked (the light), never for a saved frame. `assumed`: the
    owner's reason when they vouch for an empty bed (`--assume-empty`), kept in the reference.

    Schema 2 (bed_refs): the record also carries the printer and camera it was taken with, the picture's hash, the
    settled Z, the light and its verification, the validation of the PICTURE (bed_refcheck: usable, not that the
    bed is empty), the ledger generation and `batch`. `light_check()` returns the `LightReport.to_dict()` of the
    capture: the light is recorded `on` only when the picture is lit AND the light was READ as on after the settle
    (a command alone is `unknown`); without it `light_state()` is the caller's unverified word. `provenance`
    (bed_refs.provenance) says who vouched the bed was empty: without it, or an `assumed` reason, the record is
    `unvalidated` — nothing is ever inferred from the pixels. `z_source`: where Z came from (default: the printer
    read after the settle; `from-file` for a saved frame, whose settled Z is unknown)."""
    now = time.time() if now is None else now
    from errors import UsageError

    before: dict[str, Any] | None = None

    def ready_for_exposure() -> None:
        nonlocal before
        if frame is None and before_frame is not None:
            before_frame()
        if capture_guard is not None:
            before = capture_guard.sample()

    z, jpeg = _reference_frame(device, camera, printer_fn, frame, frame_z, ready_for_exposure, cfg)
    if capture_guard is not None:
        if before is None:
            raise UsageError("saved frame has no simultaneous parking telemetry", command="printer bed")
        capture_conditions = capture_guard.finish(before, jpeg)
    d = refs_dir(device.name)
    d.mkdir(parents=True, exist_ok=True)
    staged = prepare_reference(device, cfg, d, plate=plate, z=z, jpeg=jpeg, frame_z=frame_z, now=now,
                               from_file=frame is not None,
                               z_source=z_source or ("from-file" if frame is not None else "printer-read"),
                               light_state=light_state, light_check=light_check, assumed=assumed,
                               provenance=provenance, batch=batch, capture_conditions=capture_conditions)
    with _flock(d / ".capture.lock"):  # two captures must not interleave their sibling files
        return store_staged(d, staged)


@dataclass(frozen=True)
class Staged:
    """A reference that passed every check of `prepare_reference` and is ready to be written (`store_staged`)."""

    kind: str
    z: float
    jpeg: bytes
    img: Any
    volume: Any
    surface: Any
    source: str
    match: ZMatch
    now: float
    tags: bed_refs.Tags
    extras: dict[str, Any]


def prepare_reference(device: Device, cfg: BedConfig, d: Path, *, plate: bool, z: float, jpeg: bytes,
                      frame_z: float | None, now: float, from_file: bool, z_source: str,
                      light_state: Callable[[], str] | None = None,
                      light_check: Callable[[], Mapping[str, Any] | None] | None = None,
                      assumed: str | None = None, provenance: Mapping[str, Any] | None = None,
                      batch: str | None = None, capture_conditions: Mapping[str, Any] | None = None) -> Staged:
    """Everything `capture_reference` checks before it writes: the bed is in the camera's view at `z`, the frame
    decodes, the ledger is readable, the picture was not revoked; and the schema-2 record (picture validation,
    light and its verification, provenance). Writes nothing: a multi-height capture prepares them ALL first."""
    from errors import UsageError

    match = z_match(device, cfg)
    hidden = out_of_view(match, z, thresholds_for(cfg))
    if hidden is not None:  # a reference there would read every low part as a clear bed
        raise UsageError(f"{device.name}: {hidden}; a reference there cannot show parts on the bed",
                         command="printer bed",
                         remediation=["Capture with the bed at a Z where the camera sees it: the Z the printer rests at "
                                      "after a job or a home (`3d printer bed reference NAME` lists the references)."])
    try:
        img = decode_small(jpeg)
    except ValueError as exc:
        raise UsageError(f"{'the --from frame' if from_file else 'the camera frame'} is unusable: {exc}",
                         command="printer bed") from exc
    _refuse_occupied_reference(device, cfg, img, z, now, plate=plate)
    volume, surface, source = build_masks(device, cfg, z, img.shape[:2])
    tags, extras = _new_record(device, cfg, d, jpeg=jpeg, img=img, surface=surface, z=z, frame_z=frame_z, now=now,
                               z_source=z_source, light_state=light_state, light_check=light_check, assumed=assumed,
                               provenance=provenance, batch=batch)
    if capture_conditions is not None:
        extras["capture_conditions"] = dict(capture_conditions)
    return Staged("plate" if plate else "noplate", z, jpeg, img, volume, surface, source, match, now, tags, extras)


def _refuse_occupied_reference(device: Device, cfg: BedConfig, img: Any, z: float, now: float,
                                *, plate: bool) -> None:
    """A current positive detection against trusted evidence vetoes an empty-plate claim.
    No suitable existing reference means bootstrap depends on explicit physical inspection;
    it never means the camera proved emptiness.
    """
    from errors import UsageError

    if not plate:
        return
    previous = RefStore(device.name).load()
    if not previous:
        return
    ctx = bed_refs.JudgeContext(light="on", plate=cfg.plate,
                                max_age_days=cfg.reference_max_age_days, now=now)
    th = thresholds_for(cfg)
    verdict = classify(img, previous, z, device.name, th, z_match(device, cfg), ctx)
    if occupied_confident(verdict, th, cfg.auto_view_min):
        raise UsageError("objects visible on the plate: an empty confirmation cannot replace the reference",
                         command="printer bed")
    if verdict.plate == MISSING:
        raise UsageError("build plate missing or covered: reference refused", command="printer bed")


def store_staged(d: Path, st: Staged) -> dict[str, Any]:
    """Publish only a reference whose image, light, emptiness and parked-head evidence all pass."""
    from errors import UsageError
    from printer_ops.reference_conditions import record_problems

    problems = record_problems(st.extras)
    if problems:
        raise UsageError("reference conditions failed: " + "; ".join(problems), command="printer bed")
    return _store_reference(d, st.kind, st.z, st.jpeg, st.img, st.volume, st.surface, st.source, st.match, st.now,
                            st.tags, st.extras)


def _camera_source(device: Device, cfg: BedConfig) -> str:
    """Which camera the bed frames come from: `watch.bed.camera` when set, else the printer's `watch.vision.camera`."""
    from printer_ops.camera import camera_spec

    if cfg.camera is not None:
        return f"bed:{cfg.camera}"
    spec = camera_spec(device)
    return f"{spec.kind}:{spec.snapshot or ''}"


def camera_info(device: Device, cfg: BedConfig, jpeg: bytes) -> dict[str, Any]:
    """The `camera` block of a record: a fingerprint of what the pixels are mapped with (the calibration, or the
    `watch.bed.roi` polygon), where the calibration came from, and the camera's native image size."""
    import hashlib

    from vision_geometry import load_calibration

    size = jpeg_size(jpeg)
    cam = camera_model(device, cfg)
    if cam is not None:
        kind, basis = "cal", repr(cam)
        source = "file" if load_calibration(device.name) is not None else "bundled"
    elif cfg.roi is not None:
        kind, basis, source = "roi", repr(cfg.roi), "roi"
    else:
        kind, basis, source = "none", "", "none"
    basis += f"|{_camera_source(device, cfg)}"  # another camera of the same size is another camera
    return {"fingerprint": f"{kind}:{hashlib.sha256(basis.encode()).hexdigest()[:16]}", "calibration": source,
            "image_width": None if size is None else size[0], "image_height": None if size is None else size[1]}


def live_identity(device: Device, cfg: BedConfig, jpeg: bytes | None = None, now: float | None = None) -> bed_refs.LiveIdentity:
    """What the printer and camera are NOW, for `bed_refs.assess` (`jpeg`: a frame whose native size is the
    camera's current one; None: the size is not checked)."""
    info = camera_info(device, cfg, jpeg or b"")
    size = None if info["image_width"] is None else (info["image_width"], info["image_height"])
    return bed_refs.LiveIdentity(device.name, cfg.plate, info["fingerprint"], size, cfg.reference_max_age_days,
                                 time.time() if now is None else now)


def _new_record(device: Device, cfg: BedConfig, d: Path, *, jpeg: bytes, img: Any, surface: Any, z: float,
                frame_z: float | None, now: float, z_source: str, light_state: Callable[[], str] | None,
                light_check: Callable[[], Mapping[str, Any] | None] | None, assumed: str | None,
                provenance: Mapping[str, Any] | None, batch: str | None) -> tuple[bed_refs.Tags, dict[str, Any]]:
    """(the tags, the schema-2 keys) of a capture. The picture is validated (usable: plate in view, lit, not clipped);
    that never says the bed is empty, only `provenance` does."""
    import bed_refcheck
    from errors import UsageError

    cam = camera_model(device, cfg)
    view = z_match(device, cfg).picker_view(z) if cam is not None or cfg.views else None
    check = bed_refcheck.frame_validity(img, surface, view)
    lit = float(check.metrics.get("luma_p50", 0.0)) >= bed_refcheck.MIN_MEDIAN_LUMA
    report = None if light_check is None else light_check()
    if report is not None:
        state, light_info = bed_refs.light_for_record(report, lit)
    else:  # the caller's unverified word about the light
        state = bed_refs.LIGHT_UNKNOWN if light_state is None else light_state()
        light_info = {"commanded": None, "verified_on": None, "image_lit": lit, "unavailable": False}
    if assumed:
        given = provenance or {}
        provenance = bed_refs.provenance("owner-assumed", str(given.get("method") or "capture"), why=assumed,
                                         evidence=given.get("evidence"))
    try:
        ledger = bed_refs.load_ledger(device.name, d)
    except bed_refs.LedgerError as exc:
        raise UsageError(f"{device.name}: the reference ledger is unreadable ({exc})", command="printer bed",
                         remediation=["Repair or remove ledger/ledger.json of the printer's reference directory."]) from exc
    if bed_refs.reference_id(jpeg) in ledger.revoked:
        raise UsageError(f"{device.name}: this exact picture was revoked by a reset", command="printer bed",
                         remediation=["Capture a new frame of the empty bed instead of the revoked one."])
    extras = bed_refs.build_record(
        printer=device.name, printer_model=device.model, camera=camera_info(device, cfg, jpeg), jpeg=jpeg,
        z_requested=frame_z, z_settled=None if z_source == "from-file" else z, z_source=z_source,
        light_check=light_info, provenance=provenance,
        validation=bed_refs.validation_record(check.ok, check.reasons, check.metrics, now),
        generation=ledger.generation, batch=batch, now=now)
    return bed_refs.Tags(state, cfg.plate, assumed), extras


def _drop_replaced(d: Path, kind: str, z: float, match: ZMatch, tags: bed_refs.Tags, now: float) -> list[Path]:
    """Archive the stored reference a new one replaces (never unlink it): the same kind, plate type and light state
    at a Z the new one stands for (ZMatch). References of another plate type or light state stay. -> the archived
    files (a failed multi-height publish puts them back)."""
    archived: list[Path] = []
    for old in d.glob(f"{kind}-z*.json"):
        try:
            meta = json.loads(old.read_text(encoding="utf-8"))
            oz = float(meta.get("z"))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        same = (str(meta.get("plate") or bed_refs.DEFAULT_PLATE) == tags.plate
                and (meta.get("light") if meta.get("light") in bed_refs.LIGHT_STATES else bed_refs.LIGHT_UNKNOWN)
                == tags.light)
        if same and match(oz, z):
            archived += bed_refs.archive_reference_files(d, old.stem, why="replaced by a newer reference", now=now)
    return archived


def _store_reference(d: Path, kind: str, z: float, jpeg: bytes, img: Any, volume: Any, surface: Any, source: str,
                     match: ZMatch, now: float, tags: bed_refs.Tags,
                     extras: Mapping[str, Any] | None = None) -> dict[str, Any]:
    import cv2

    _drop_replaced(d, kind, z, match, tags, now)
    meta_path = d / f"{bed_refs.stem(kind, z, tags.plate, tags.light)}.json"
    _sibling(meta_path, ".jpg").write_bytes(jpeg)
    cv2.imwrite(str(_sibling(meta_path, ".volume.png")), volume.astype("uint8") * 255)
    cv2.imwrite(str(_sibling(meta_path, ".surface.png")), surface.astype("uint8") * 255)
    meta = {"kind": kind, "z": z, "ts": now, "roi_source": source, "width": img.shape[1], "height": img.shape[0],
            "volume_share": round(float(volume.mean()), 4), "surface_share": round(float(surface.mean()), 4),
            "plate": tags.plate, "light": tags.light}
    if tags.assumed:
        meta["assumed_empty"] = tags.assumed
    meta.update(extras or {})
    meta_path.write_text(json.dumps(meta, indent=1), encoding="utf-8")  # last: RefStore keys on the .json
    return {**meta, "path": str(_sibling(meta_path, ".jpg"))}


def _listed_status(meta_path: Path, meta: dict[str, Any], ledger: bed_refs.Ledger | None,
                   live: bed_refs.LiveIdentity) -> bed_refs.Assessment:
    """The status shown for one stored record (`bed_refs.assess`); a legacy record is identified by its picture."""
    if not isinstance(meta.get("id"), str):
        with suppress(OSError):
            meta = {**meta, "id": bed_refs.reference_id(_sibling(meta_path, ".jpg").read_bytes())}
    if ledger is None:
        return bed_refs.Assessment(bed_refs.UNVALIDATED, ("the ledger is unreadable: revocations are unknown",),
                                   meta.get("id"), None)
    return bed_refs.assess(meta, ledger, live)


def list_references(printer: str, cfg: BedConfig | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """The stored references with their plate type, light state and age (`stale` against
    `cfg.reference_max_age_days` when the config is given)."""
    now = time.time() if now is None else now
    max_days = None if cfg is None else cfg.reference_max_age_days
    live = bed_refs.LiveIdentity(printer, None if cfg is None else cfg.plate, None, None, max_days, now)
    try:
        ledger: bed_refs.Ledger | None = bed_refs.load_ledger(printer, refs_dir(printer))
    except bed_refs.LedgerError as exc:
        _log(f"ledger of {printer} unreadable: {exc}")
        ledger = None
    out = []
    for p in reference_files(refs_dir(printer)):
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or meta.get("kind") not in ("plate", "noplate") \
                    or not math.isfinite(float(meta["z"])):
                raise ValueError("not a reference (kind, finite z)")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            _log(f"skipping reference {p}: {exc}")
            continue
        age = bed_refs.age_days(float(meta.get("ts", 0)), now)
        status = _listed_status(p, meta, ledger, live)
        out.append({**meta, "plate": str(meta.get("plate") or bed_refs.DEFAULT_PLATE), "light": _meta_light(meta),
                    "path": str(_sibling(p, ".jpg")), "age_days": None if age is None else round(age, 1),
                    "stale": age is not None and max_days is not None and age > max_days,
                    "id": status.id, "status": status.status, "reasons": list(status.reasons),
                    "provenance": meta.get("provenance"), "generation": meta.get("generation"),
                    "ledger_generation": status.generation})
    return out


# ---- CLI ------------------------------------------------------------------------------------

USAGE = """3d printer bed inspect NAME [--frames 3..9] [--out DIR] [--json]
3d printer bed inspect NAME --heights 30,60 --part-height 0 [--yes]
  inspect: fresh lit frame series with telemetry; no moves during a job. See inspect --help.

3d printer bed check NAME [--expect empty|part] [--no-move] [--part-height MM] [--json]
3d printer bed check NAME --assume-empty "WHY" [--assume-empty-ttl MIN] [--no-move] [--part-height MM] [--json]
3d printer bed status NAME [--json] [--max-age S] [--best-view | --no-move] [--part-height MM]
3d printer bed reference NAME [--json]
3d printer bed reference NAME --show [--id ID | --z Z] [--sheet [OUT.jpg]] [--json]
3d printer bed reference NAME --check [--id ID | --z Z] [--confirm-empty "WHY"] [--json]
3d printer bed reference NAME --reset (--id ID | --z Z[,Z..] | --all) [--plate P] [--light on|off] [--why TEXT] [--delete --yes] [--json]
3d printer bed reference NAME --capture --confirm-empty WHY [--best-view] [--no-plate] [--from FRAME.jpg --z Z] [--json]
3d printer bed reference NAME --capture --heights Z1,Z2,... --confirm-empty WHY [--no-plate] [--part-height MM] [--json]
3d printer bed reference NAME --refresh [--assume-empty "WHY"] [--part-height MM] [--json]
3d printer bed calibrate NAME [--z-from A --z-to B --z-step S] [--part-height MM] [--json]
3d printer bed monitor NAME [--duration S]
  Bed state from the printer's camera (issue #303): is the bed clear, is the build plate on.
  Needs one reference frame of the EMPTY bed WITH the plate per printer and resting Z, taken
  where the printer rests after a job (U1: Z 200, and Z 10 after a G28; K1 SE: half of Z
  max) — the bed moves in Z. With a camera calibration a reference stands for any Z where the
  bed looks the same (moved < 1.5 px), and where the bed is out of the camera's view (U1 Z 275
  after a home) the state is unknown and no reference is taken; without one (watch.bed.roi)
  a reference is used only within watch.bed.z_tol_mm (default 0.5 mm) of the current Z.

  check       THE tool to look at the bed: a fresh frame judged from where the camera sees the
              plate. An idle printer's bed is moved in Z ONLY (the guarded move of "Auto view",
              even when watch.bed.auto_view is off), judged, put back; --no-move judges at the
              current Z. Result: empty | objects | out-of-view | unknown | busy (printing: the
              bed belongs to the job, nothing is moved or asked: `3d printer watch NAME --job`
              watches a running print). --expect part reads the same pixels as part-present |
              part-gone (after a print: is the part still on the plate?). `fraction` = share of
              the bed view that differs from the empty-bed reference; `frame` = the annotated
              picture (ROI cyan, changed pixels red), `raw_frame` = the camera frame it came
              from. Exit 1 when --expect is given and the result differs from it (and for
              unknown / out-of-view / busy), else 0.
  --assume-empty "WHY"   the owner looked and the bed IS empty (the camera is wrong): after the normal check
              this records who ($USER), when, why, the verdict, the frame paths, Z and light as
              assume-empty-<ts>.json in ~/.cache/3d-cli/vision/bed/ and as the small record
              ~/.local/state/3d-cli/bed/NAME.assumed.json. The `bed` line of the preflight (`3d
              print-preflight --printer`, `3d printer start`) then PASSES with the note "owner confirmed
              empty at <time>: WHY" for --assume-empty-ttl minutes (default 60) as long as no job has
              started since (Moonraker's newest history job id / print_stats.filename are recorded and
              compared; without a history only the file name is). It never overrides a printing printer,
              nor a camera that sees the plate missing; WHY must say something. Exit 0 when recorded.
  status      the bed now: clear | occupied | unknown, plate present | missing | unknown,
              with the reason and an evidence frame (~/.cache/3d-cli/vision/bed/). With
              --max-age S the `3d printer watch` monitor's last verdict is used when it was
              confirmed within S seconds at the same Z; otherwise one fresh frame is judged
              (a frozen camera, no new frame within 6 s, never reads as a clear bed).
  reference   list the references with their id, status (valid | unvalidated | invalid | incompatible |
              stale | revoked), the reasons and whether the job watch may compare against them (the same
              check the job watch makes). Only a `valid` reference taken in a known light establishes a
              clear bed or a missing part: any other (a legacy record, an unverified light, a stale or
              revoked one) gives `unknown` with the reason and the command that takes a valid one.
              --show [--id ID | --z Z] prints the record (raw image path, Z requested and settled, light and
              whether it was read on after the settle, captured time, validation pass/fail REASONS, hash,
              provenance, ledger generation), writes an overlay of the plate on the raw image and, with
              --sheet [OUT.jpg], a labelled contact sheet; local files only.
              --check [--id ID | --z Z] validates the pixels of stored references (plate in view, lit, not
              clipped) and records it, without moving or asking anything; exit 1 when one fails. It never
              proves the bed was empty: --confirm-empty "WHY" (needs --id or --z) records YOUR word, as
              provenance owner-assumed. A legacy reference never gets a verified light that way: for the
              job watch capture a new one.
              --reset (--id ID | --z Z[,Z..] | --all) [--plate P] [--light on|off] [--why TEXT] revokes ONLY the
              selected references: the ledger generation goes up, a job watch in progress drops its cache on
              the next reading and is BLIND until a new valid lit reference is captured; the files stay
              (--delete --yes moves them to archive/; nothing is ever unlinked).
              --capture needs --confirm-empty WHY after inspecting an empty plate and a configured
              watch.bed.reference_park_xy verified in a photo. The command does not move XY.
              Idle/homed/stationary head telemetry, light readback and >=85% plate view are required.
              Missing evidence refuses publication; --from cannot fabricate the historical telemetry.
              --capture takes one now (printer not printing, bed clear,
              plate on); --capture --heights Z1,Z2,... --confirm-empty WHY takes one per toolhead Z in ONE trip of the bed (idle,
              homed, writable printer; the light switched on once and READ back on at every height; every
              picture validated; all or nothing; the bed and the light put back); --capture --no-plate takes the bare-bed one (plate off), which makes
              plate detection reliable. --from FRAME.jpg --z Z stores a saved frame of the
              empty bed taken at gcode Z instead of grabbing one. Stored in
              ~/.local/share/3d-cli/bed/NAME/. --best-view moves the bed (as `check`) to where
              the camera sees the plate and takes the reference THERE, then puts the bed back.
              --refresh replaces a stale reference (see "References"): the best view, the light on,
              the bed put back; it stores the frame only when that very frame is a confident `clear`
              with the plate on in a good view with the light on (else it refuses, with the reason,
              and nothing is stored); --assume-empty "WHY" is the owner's word that the bed is empty:
              it replaces that check (WHY is kept in the reference and in the journal).
  calibrate   learn how much of the plate the camera sees at each Z, for a printer with neither a
              camera calibration nor a `watch.bed.roi`: an IDLE printer's bed is moved in Z only (the
              guarded move of `check`, within its floor and ceiling: --part-height MM, default the last
              job's object_height; --z-from/--z-to default to those limits, --z-step to 20 mm), a frame
              is taken at every Z of the grid with the light on, the plate is FOLLOWED from the empty-bed
              reference (or `watch.bed.plate_mask`) frame to frame, its visible share per Z and its
              polygon are stored in ~/.local/share/3d-cli/bed/NAME/calibration.json, and the bed is put
              back. `check` / `status` / the auto view then know where the plate shows (`watch.bed.views`
              overrides). Without a reference and a plate_mask the largest dark low-saturation region
              of each frame is used: rough, check the result. Refused while the printer is not idle.
  monitor     the loop `3d printer watch` runs per printer with `watch.bed.enabled: true`:
              JSON lines on stdout (events bed_clear, bed_occupied, plate_present,
              plate_missing; the warning bed_unknown when the first verdict after a job
              cannot tell). Nothing is grabbed while the printer prints.

Config (fleet/printers.yaml or printer-devices.yaml, `<name>.watch.bed`):
  enabled: true            run the monitor in `3d printer watch` and the `bed` start gate
  roi: [[x, y], ...]       bed polygon (0..1 of the frame) at the reference Z; default: the
                           camera calibration, else the whole frame (`plate_mask` is the same key)
  views: {70: 1.0, 200: 0.15}  Z (mm) -> share of the plate in the frame there, for a camera without
                           a calibration; overrides what `bed calibrate` learnt (linear between the
                           Zs, unknown beyond them)
  camera: http://HOST:8080/?action=snapshot   the bed camera's snapshot URL (default
                           watch.vision.camera, else the printer model's camera)
  interval_s, stale_s, volume_height_mm
  z_tol_mm                 reference Z tolerance for a watch.bed.roi (uncalibrated) camera
  thresholds: {clear_max: 0.05, level: 30}   per-printer overrides of the tuned pixel thresholds
                           (level, detrend_px, edge_px, clear_blob_px, clear_max, occupied_blob_px,
                           occupied_min, plate_missing_min, plate_tie, surface_min, change_min,
                           settle_frames, match_px, view_min, shift_px, open_px, low_view,
                           occupied_blob_low_px, light_norm)
  Objects are judged robustly: a pixel that matches the reference within shift_px (3) counts as
  unchanged (a bed parked at another Z, a vibrating camera), changed regions are opened with an
  open_px (5) square (a moved cable, an edge line), and where the camera sees less than low_view
  (0.5) of the bed (U1 at Z 200: 15 %) most of the ROI is the machine and the room behind it, so
  only a region of occupied_blob_low_px (1200) or occupied_min of the ROI says "occupied"; a
  smaller one stays "unknown" with the hint to `bed check` from a better Z. Light and exposure
  changes are mapped out per channel, then smooth gradients are detrended. When the light differs
  from the reference's (the brightness of the bed at its dark, middle or bright end off by more than
  x0.8..x1.25: day vs night, the printer's light on vs off, a gamma; lib/bed_norm.py) a pixel also needs
  its local TEXTURE (luminance over its neighbourhood spread) to have changed, which gain, offset and
  tone curves leave alone: pixels only the colour difference flags are the light, so a frame that would
  read `occupied` by colour alone is `unknown` (the verdict says "the light, not a part"), never
  `occupied`; a real part changes both and stays `occupied`. At a low view (see low_view) the texture
  channel may rescue an `occupied` but does not call the bed clear. thresholds.light_norm: 0 turns it off.
  The camera is the printer's watch.vision.camera (a printer without one cannot enable the bed check).
  clear_ack: {enabled: true, command: STEPPER_BUZZ STEPPER=stepper_z, debounce_minutes: 10,
              min_z_mm: 10}   one motor sound after bed_clear (the command must be in
                           trusted_macros; only while the printer is idle/complete/cancelled)
  auto_view: true|false    move the bed in Z to where the camera sees the whole plate (see "Auto
                           view"); off unless set (fleet/printers.yaml: true for the U1)
  auto_view_min: 0.85      share of the plate that must be in the frame; below it the bed is moved
  auto_view_part_mm: 60    declared height of the tallest thing that may stand on the bed (mm)
  light: {object: "output_pin chamber_light", on_gcode: LIGHT_ON, off_gcode: LIGHT_OFF, settle_s: 1.5,
          enabled: false}  the printer's light for every camera frame (see "Light"); all keys optional
  plate: textured          the plate type in use (default `default`): references are kept per plate type
  reference_max_age_days: 30   a reference older than this never makes a verdict `occupied` (see "References")
  auto_reference: true     refresh the reference by itself after a confident clear check (default false)

References (per printer, plate type, light state and view):
  Each reference records the plate type (`watch.bed.plate`), whether the printer's light was on, and when
  it was taken. A frame is judged against the reference of its own light state first; the other light
  state is a fallback, judged by colour and texture (see light_norm) and marked `reference_light_mismatch`
  in the verdict. A reference older than `watch.bed.reference_max_age_days` (30), or taken with another
  plate type, makes an `occupied` an `unknown` with the reason and `bed reference NAME --refresh`.
  `--refresh` replaces the reference of the same plate type, light state and view. With
  `watch.bed.auto_reference: true` `bed status` / `bed check` and the one-shot `bed-free` check at the
  job's end refresh it by themselves when the check is a confident `clear` in a good view with the light on
  (idle printer only); each automatic refresh is one JSON line in ~/.local/state/3d-cli/bed/NAME.refs.log.

Auto view (status; also the `bed` line of `3d print-preflight --printer` and `3d printer start`):
  The U1 rests at Z 200 after a job, where its camera sees ~15 % of the plate: window light there
  read as "occupied". When the share of the plate in the frame at the current Z is under
  auto_view_min, the printer is idle/complete/cancelled, Z is homed and an empty-bed reference
  stands at a better Z, `status` moves the bed in Z ONLY (G90, G1 Z F600, M400: no X/Y, no home,
  no macro) to the nearest Z that shows >= auto_view_min (views within 10 points of the best are
  equal), waits for the camera, judges a fresh frame there and puts the bed back in a `finally`
  (a marker file undoes an interrupted check at the next one). The verdict names the Z used and
  what was done in `view`. NEVER moved: while printing/paused/busy (the verdict says "bed not
  moved, view not judged" and is never clear), not homed ("cannot move: not homed": the check
  never homes), a read-only printer, or when the height of what may stand on the bed is unknown:
  the floor is that height + 15 mm (--part-height / auto_view_part_mm, else the last job's
  object_height from Moonraker's file metadata) and never below Z 10; the ceiling is
  resume.z_max_mm - 5. Without a Z that qualifies the old verdict stands, with the reason.
  --best-view   move even when watch.bed.auto_view is off
  --no-move     never move (the camera judges at the current Z)
  --part-height MM   the tallest thing that may stand on the bed, for this call
  The `3d printer watch` monitor never moves the bed and judges nothing while a check has it away.

Light (check, status, reference --capture, the `bed` line of the preflight, `printer watch --job`):
  A frame of a dark chamber is not comparable to the reference, so the printer's own light is switched
  on before every frame and put back as it was found (also after a failure). The light is the Moonraker
  object `led NAME` / `neopixel NAME` / `dotstar NAME` (SET_LED) or `output_pin NAME` (SET_PIN) whose
  name contains light, lamp, led or chamber; `watch.bed.light.object` names it when the guess is wrong
  and `on_gcode` / `off_gcode` run a macro instead (each command must be SET_LED, SET_PIN or in
  trusted_macros). Its state is read first (read-only objects/query): a light that is already on is
  left alone; settle_s (1.5 s) is the wait after switching on. No light found: the verdict says
  "no light found" and the frame is taken as it is. While a job prints nothing is touched, except
  that the job watch takes its frame with the light on when it was off and restores it right after.
  The `light` key of the verdict (`--json`) and a `light:` line of the text say what happened. The
  `3d printer watch` monitor only reads idle frames and never touches the light; `enabled: false`
  turns the whole thing off for a printer.

Examples:
  3d printer bed check u1                        # move the bed to the camera, look, put it back
  3d printer bed check u1 --expect part --json   # after a print: is the part still on the plate?
  3d printer bed check u1 --assume-empty "plate wiped, I looked"            # the camera is wrong: say so, on record
  3d printer bed check u1 --assume-empty "empty" --assume-empty-ttl 15 --no-move
  3d printer bed check k1se --no-move --expect empty
  3d printer bed reference u1 --capture --best-view --confirm-empty "I cleared and inspected the plate"   # new empty-bed reference from the best view
  3d printer bed reference u1 --capture --confirm-empty "I cleared and inspected the plate"
  3d printer bed reference u1 --refresh                       # new reference after a confident clear check
  3d printer bed reference u1 --refresh --assume-empty "plate wiped and empty, I looked"
  3d printer bed reference u1                                 # list: id, status (valid|unvalidated|invalid|incompatible|stale|revoked), job-watch use
  3d printer bed reference u1 --json
  3d printer bed reference u1 --show --id 3fa9c1d2e4b7        # the record, an overlay on the raw image (local files only)
  3d printer bed reference u1 --show --z 200 --sheet          # a contact sheet of the references at Z 200
  3d printer bed reference u1 --show --z 200 --sheet /tmp/u1-refs.jpg
  3d printer bed reference u1 --check                         # validate the stored pictures (never decides the bed was empty)
  3d printer bed reference u1 --check --id 3fa9c1d2e4b7 --confirm-empty "plate was bare, I looked"
  3d printer bed reference u1 --reset --id 3fa9c1d2e4b7 --why "wrong plate"   # revoke one; files stay
  3d printer bed reference u1 --reset --z 200,10 --plate default --light on
  3d printer bed reference u1 --reset --all --delete --yes    # revoke all and move the files to archive/
  3d printer bed reference u1 --capture --heights 10,30 --confirm-empty "I cleared and inspected the plate"  # use only validated visible heights
  3d printer bed reference u1 --capture --heights 10,200 --no-plate --part-height 0 --confirm-empty "I cleared and inspected the plate"
  3d printer bed calibrate k1se --part-height 40            # learn the plate's view per Z
  3d printer bed calibrate k1se --z-from 40 --z-to 200 --z-step 10 --json
  3d printer bed status u1
  3d printer bed status u1 --no-move
  3d printer bed status u1 --best-view --part-height 0   # the plate is empty: look at the whole of it
  3d printer bed status k1se --json | jq .bed"""


def _cmd_reference(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int:
    """`bed reference`: list the references, --capture one (from the camera, the best view or a saved frame),
    or --refresh the stale one (bed_refresh.py)."""
    if args.refresh:
        import bed_refresh

        return bed_refresh.cmd_refresh(args, device, cfg)
    import bed_reference_cli

    handled = bed_reference_cli.dispatch(args, device, cfg)  # list / --show / --check / --reset / --capture --heights
    if handled is not None:
        return handled
    frame = None
    if args.from_file:
        path = Path(args.from_file).expanduser()
        if not path.is_file():
            from errors import InputNotFound

            raise InputNotFound(str(path), command="printer bed")
        frame = path.read_bytes()
    if args.best_view and args.from_file:
        from errors import UsageError

        raise UsageError("--best-view and --from contradict each other", command="printer bed",
                         remediation=["--best-view moves the bed and photographs it; --from stores a saved frame."])
    if args.best_view:
        ref = capture_reference_best_view(device, cfg, plate=not args.no_plate, part_height=args.part_height,
                                          confirm_empty=args.confirm_empty)
    else:
        ref = _capture_lit(device, cfg, plate=not args.no_plate, frame=frame, frame_z=args.z,
                           confirm_empty=args.confirm_empty)
    print(json.dumps(ref, indent=1, default=str) if args.json else
          f"{ref['kind']} reference of {device.name} at Z {ref['z']:.1f}: {ref['path']}\n"
          f"  ROI: {ref['roi_source']} ({ref['volume_share']:.1%} of the frame; "
          f"bed surface {ref['surface_share']:.1%})" + _light_line(ref))
    return 0


def _capture_lit(device: Device, cfg: BedConfig, *, plate: bool, frame: bytes | None,
                 frame_z: float | None, confirm_empty: str | None = None) -> dict[str, Any]:
    """`capture_reference`; a camera frame (not a saved one) is taken with the printer's light on."""
    from errors import UsageError
    from printer_ops import make_adapter
    from printer_ops.reference_conditions import CaptureGuard

    if frame is not None:
        raise UsageError("a saved image lacks simultaneous parked-head and light telemetry: cannot publish it "
                         "as a new trusted reference", command="printer bed")
    adapter = make_adapter(device, timeout=10.0)
    guard = CaptureGuard(adapter, cfg.reference_park_xy)
    guard.sample()
    light = LightSession(adapter, cfg.light, note="the reference frame", blocked=write_block(device))
    with light:
        ref = capture_reference(device, cfg, plate=plate, frame_z=frame_z, before_frame=light.on,
                                light_check=light.checked_report,
                                provenance=bed_refs.provenance("operator-capture", "capture"),
                                assumed=confirm_empty, capture_guard=guard)
    ref["light"] = light.report.to_dict()
    return ref


def _light_line(v: dict[str, Any]) -> str:
    """The `light:` line of a check / status / reference text ('' when the verdict has no light report)."""
    light = v.get("light")
    return f"\n  light: {light['text']}" if isinstance(light, dict) and light.get("text") else ""


def _assume_line(c: dict[str, Any]) -> str:
    a = c.get("assume_empty")
    if not isinstance(a, dict):
        return ""
    if not a.get("recorded"):
        return f"\n  owner confirmation NOT recorded: {a.get('refused')}"
    until = time.strftime("%H:%M", time.localtime(float(a["until"])))
    return (f"\n  owner confirmed empty: recorded in {a['evidence']}; the preflight `bed` line passes until {until} "
            "(ttl) while no job starts")


def _cmd_check(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int:
    from printer_ops import bed_override

    c = check_view(device, cfg, mode="never" if args.no_move else "force", expect=args.expect,
                   part_height=args.part_height)
    if args.assume_empty is not None:
        c["assume_empty"] = bed_override.confirm_empty(
            device, c, why=args.assume_empty, ttl_min=bed_override.DEFAULT_TTL_MIN if args.assume_empty_ttl is None
            else args.assume_empty_ttl)
    ok = c["assume_empty"]["recorded"] if "assume_empty" in c else c["ok"]  # the owner's word is the outcome
    if args.json:
        print(json.dumps(c, indent=1, default=str))
        return 0 if ok else 1
    frac = "" if c.get("fraction") is None else f" ({c['fraction']:.1%} of the bed view differs from the empty bed)"
    moved = (c.get("view") or {}).get("action")
    print(f"{device.name}: {c['result']}{frac}; Z {_fz(c.get('z'))}"
          + (f", bed {moved}" if moved else "") + f"\n  {c.get('reason', '')}"
          + (f"\n  frame: {c['frame']}" if c.get("frame") else "")
          + (f"\n  camera frame: {c['raw_frame']}" if c.get("raw_frame") else "") + _light_line(c)
          + _assume_line(c))
    return 0 if ok else 1


def _cmd_status(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int:
    v = status_view(device, cfg, mode="never" if args.no_move else "force" if args.best_view else "auto",
                    max_age=args.max_age, part_height=args.part_height)
    if args.json:
        print(json.dumps(v, indent=1, default=str))
    else:
        print(f"{device.name}: bed {v['bed']}, plate {v['plate']} (Z {_fz(v.get('z'))}; {v['source']}, "
              f"{v.get('age_s', 0):.0f} s ago)\n  {v.get('reason', '')}" + (f"\n  frame: {v['frame']}" if v.get("frame") else "")
              + _light_line(v))
    return 0


def _allowed_flags(args: argparse.Namespace) -> set[str]:
    """The options each subcommand takes (`reference` depends on its mode)."""
    import bed_reference_cli

    reference = {"json", "capture", "refresh"} | bed_reference_cli.mode_flags(args)
    if args.capture:
        reference |= {"no_plate", "from_file", "z", "best_view", "part_height", "confirm_empty"}
    if args.refresh:
        reference |= {"assume_empty", "part_height"}
    return {"check": {"json", "expect", "no_move", "part_height", "assume_empty", "assume_empty_ttl"},
            "status": {"json", "max_age", "best_view", "no_move", "part_height"}, "monitor": {"duration"},
            "calibrate": {"json", "z_from", "z_to", "z_step", "part_height"}, "reference": reference}[args.sub]


def _validate_refresh(args: argparse.Namespace) -> None:
    from errors import UsageError

    if args.refresh and args.capture:
        raise UsageError("--refresh and --capture contradict each other", command="printer bed",
                         remediation=["--capture stores the bed as it is now (you say it is empty); --refresh replaces "
                                      "a stale reference after a confident clear check, or after your --assume-empty."])
    if args.assume_empty is not None and not args.assume_empty.strip():
        raise UsageError("--assume-empty needs the reason: why is the bed empty?", command="printer bed",
                         remediation=['e.g. --assume-empty "I looked, the plate is empty and clean"'])
    ttl = args.assume_empty_ttl
    if ttl is not None and (args.assume_empty is None or not (math.isfinite(ttl) and ttl > 0)):
        raise UsageError("--assume-empty-ttl is a positive number of minutes and goes with --assume-empty",
                         command="printer bed", remediation=['e.g. --assume-empty "why" --assume-empty-ttl 30'])


def _refuse_stray_flags(args: argparse.Namespace) -> None:
    allowed = _allowed_flags(args)
    stray = [f"--{k.replace('_', '-')}" if k != "from_file" else "--from" for k, v in vars(args).items()
             if k not in {"sub", "name", "help"} | allowed and v is not None and v is not False]
    if stray:
        from errors import UsageError

        raise UsageError(f"`printer bed {args.sub}` does not take {', '.join(stray)}", command="printer bed",
                         remediation=["See `3d printer bed --help`."])


def _validate_args(args: argparse.Namespace, rest: list[str]) -> None:
    if rest:
        from errors import UsageError

        raise UsageError(f"unknown arguments for `printer bed {args.sub}`: {' '.join(rest)}", command="printer bed",
                         remediation=["See `3d printer bed --help`."])
    if args.sub == "reference":
        import bed_reference_cli

        bed_reference_cli.validate_modes(args)  # before the stray flags: "--show and --reset contradict" beats "--reset"
    _refuse_stray_flags(args)
    if args.best_view and args.no_move:
        from errors import UsageError

        raise UsageError("--best-view and --no-move contradict each other", command="printer bed",
                         remediation=["Pass one: --best-view moves the bed to the best inspection Z, --no-move never."])
    _validate_refresh(args)
    if args.sub == "reference":
        import bed_reference_cli

        bed_reference_cli.validate(args)
    if args.part_height is not None and not (math.isfinite(args.part_height) and args.part_height >= 0):
        from errors import InvalidArgument

        raise InvalidArgument("--part-height", str(args.part_height), ["a height in mm, 0 or more"],
                              command="printer bed")


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 1
    import bed_reference_cli
    from printer_ops.devices import get_device

    ap = argparse.ArgumentParser(prog="3d printer bed", add_help=False)
    ap.add_argument("sub", choices=("check", "status", "reference", "monitor", "calibrate"))
    ap.add_argument("name")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--max-age", type=float)
    ap.add_argument("--capture", action="store_true")
    ap.add_argument("--no-plate", action="store_true")
    ap.add_argument("--duration", type=float)
    ap.add_argument("--from", dest="from_file")
    ap.add_argument("--z", type=bed_reference_cli.z_arg)
    ap.add_argument("--best-view", action="store_true")
    ap.add_argument("--no-move", action="store_true")
    ap.add_argument("--part-height", type=float)
    ap.add_argument("--expect", choices=("empty", "part"))
    ap.add_argument("--z-from", dest="z_from", type=float)
    ap.add_argument("--z-to", dest="z_to", type=float)
    ap.add_argument("--z-step", dest="z_step", type=float)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--assume-empty", dest="assume_empty")
    ap.add_argument("--assume-empty-ttl", dest="assume_empty_ttl", type=float)
    bed_reference_cli.add_arguments(ap)
    ap.add_argument("-h", "--help", action="store_true")
    args, rest = ap.parse_known_args(argv)
    if args.help:
        print(USAGE)
        return 0
    _validate_args(args, rest)
    device = get_device(args.name)
    cfg = bed_config(device)
    capturing = args.refresh or (args.capture and not args.from_file)
    if args.sub in ("monitor", "status", "check", "calibrate") or (args.sub == "reference" and capturing):
        camera_for(device, cfg)  # a printer without a camera is refused here, before any printer request
    if args.sub == "monitor":
        run_monitor(device, cfg, duration=args.duration)
        return 0
    if args.sub == "calibrate":
        import bed_calibrate

        return bed_calibrate.cmd_calibrate(args, device, cfg)
    if args.sub == "reference":
        return _cmd_reference(args, device, cfg)
    if args.sub == "check":
        return _cmd_check(args, device, cfg)
    return _cmd_status(args, device, cfg)


if __name__ == "__main__":
    from errors import ThreeDError

    sys.modules.setdefault("bed_state", sys.modules[__name__])  # bed_refresh imports this very module, not a copy
    try:
        sys.exit(main(sys.argv[1:]))
    except ThreeDError as exc:
        print(exc.render(), file=sys.stderr)
        sys.exit(exc.exit_code)
    except KeyboardInterrupt:
        sys.exit(130)
