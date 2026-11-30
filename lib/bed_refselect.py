"""bed_refselect.py — which stored reference the job watch compares one frame against (issue #789).

The job watch never learns its baseline from a job frame. Per reading this module picks, among the stored
references of this printer that `bed_refs.job_usable` accepts (status `valid` under the current ledger, lit and
the light verified, picture unchanged, of this plate type / camera / image size, not stale):

  calibrated camera   (a) a reference within the Z tolerance of the reading (`bed_state.ZMatch`), a lit one and the
                      newest first; else (b) the one whose homography-warped plate covers the largest share of the
                      plate AS THE FRAME SEES IT at the reading's Z, at least `bed_part.MIN_BASE_COVERAGE`.
  no calibration      (a watch.bed.roi polygon only) the reference the job already compares against while it stays
                      valid (the plate is followed on the picture FROM that baseline), else the nearest Z.

Nothing else: a reference that is legacy, unvalidated, invalid, stale, revoked, of another plate or camera, or taken
in an unverified light is NEVER chosen, and no axis is moved to get one. When the reference the run used so far is no
longer valid (a reset, an edited picture) the reading is refused with `dropped` set: the caller discards its cache
and the reading is blind (fail closed); the next reading selects afresh.

Numpy + OpenCV (via bed_state / bed_part); runs in the pixel tool, like bed_part.py.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import bed_refs
import bed_state as B

if TYPE_CHECKING:
    from printer_ops.bed import BedConfig
    from printer_ops.devices import Device


@dataclass(frozen=True)
class Selection:
    """The chosen reference: its record, JPEG path, assessment and the coverage it was chosen for (None: within
    tolerance or not calibrated)."""

    meta: dict[str, Any]
    path: Path
    assessment: bed_refs.Assessment
    coverage: float | None = None

    @property
    def z(self) -> float:
        return float(self.meta["z"])

    def receipt(self) -> dict[str, Any]:
        return bed_refs.receipt(
            self.meta, self.assessment, path=self.path, coverage=self.coverage
        )


@dataclass(frozen=True)
class Refusal:
    """No reference can be used for this reading. `dropped`: the id of the run's cached reference that is no longer
    valid (its cache must be discarded)."""

    reason: str
    dropped: str | None = None


@dataclass(frozen=True)
class Entry:
    """One stored reference as the job watch sees it: its record, JPEG, `bed_refs.assess` status, and `why_not`
    (None: the job watch may compare against it). `bed reference` lists and shows exactly this."""

    meta: dict[str, Any]
    path: Path
    assessment: bed_refs.Assessment
    why_not: str | None


def inventory(
    device: Device, cfg: BedConfig, jpeg: bytes | None, now: float
) -> list[Entry] | str:
    """Every stored reference of the printer with its status under the current ledger and live identity (`jpeg`:
    a frame whose size is the camera's now, None: not checked), or why the ledger cannot be read."""
    from printer_ops.bed import refs_dir

    d = refs_dir(device.name)
    try:
        ledger = bed_refs.load_ledger(device.name, d)
    except bed_refs.LedgerError as exc:
        return f"the reference ledger is unreadable ({exc}): no reference is trusted"
    live = B.live_identity(device, cfg, jpeg, now)
    out: list[Entry] = []
    for meta, path in bed_refs.stored_records(d):
        a = bed_refs.assess(meta, ledger, live)
        out.append(Entry(meta, path, a, _why_not(meta, path, a)))
    return sorted(out, key=_order)


def _order(e: Entry) -> tuple[bool, float, float]:
    return (
        e.meta.get("kind") != "plate",
        float(e.meta.get("z") or 0.0),
        -float(e.meta.get("ts") or 0.0),
    )


def eligible(
    device: Device, cfg: BedConfig, jpeg: bytes, now: float
) -> tuple[list[Selection], dict[str, str], dict[str, int]] | str:
    """(the references the job watch may use, {id: why not} of the others, count per refusal) or why the ledger
    cannot be read."""
    got = inventory(device, cfg, jpeg, now)
    if isinstance(got, str):
        return got
    usable: list[Selection] = []
    refused: dict[str, str] = {}
    counts: dict[str, int] = {}
    for e in got:
        if e.meta.get("kind") != "plate":
            continue
        if e.why_not is None:
            usable.append(Selection(e.meta, e.path, e.assessment))
            continue
        refused[str(e.meta["id"])] = e.why_not
        key = e.why_not.split(":")[0]
        counts[key] = counts.get(key, 0) + 1
    return usable, refused, counts


def _why_not(meta: dict[str, Any], path: Path, a: bed_refs.Assessment) -> str | None:
    if meta.get("kind") != "plate":
        return "noplate: only references with the plate on are compared with the part"
    if not bed_refs.job_usable(meta, a):
        if a.status != bed_refs.VALID:
            return f"{a.status}: {'; '.join(a.reasons)}"
        return "unlit: the light was not verified on when it was taken"
    try:
        problem = bed_refs.picture_problem(meta, path.read_bytes())
    except OSError as exc:
        return f"unreadable: {exc}"
    return None if problem is None else f"invalid: {problem}"


def select(
    device: Device,
    cfg: BedConfig,
    z: float,
    jpeg: bytes,
    *,
    prev_id: str | None = None,
    now: float | None = None,
) -> Selection | Refusal:
    """The reference to compare the frame `jpeg` (taken with the bed at Z `z`) against, or why there is none."""
    got = eligible(device, cfg, jpeg, time.time() if now is None else now)
    if isinstance(got, str):
        return Refusal(got, prev_id)
    usable, refused, counts = got
    if prev_id is not None and prev_id not in {str(s.meta["id"]) for s in usable}:
        why = refused.get(prev_id, "it is no longer stored")
        return Refusal(
            f"the reference {prev_id} this run compared against is no longer valid ({why})",
            prev_id,
        )
    if not usable:
        have = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "none stored"
        return Refusal(
            f"no valid lit reference ({have}): the camera cannot say whether the part is there; "
            f"`{bed_refs.fix_command(device.name, z)}`"
        )
    match = B.z_match(device, cfg)
    picked = (
        _by_calibration(usable, match, z, B.decode_small(jpeg).shape[:2])
        if match.cam is not None
        else _by_picture(usable, z, prev_id)
    )
    if picked is not None:
        return picked
    zs = ", ".join(f"{s.z:g}" for s in sorted(usable, key=lambda s: s.z))
    return Refusal(
        f"no valid lit reference covers Z {z:g} (have Z {zs}; one must show at least "
        f"{_min_cover():.0%} of the plate as the camera sees it there): `{bed_refs.fix_command(device.name, z)}`"
    )


def _min_cover() -> float:
    import bed_part

    return float(bed_part.MIN_BASE_COVERAGE)


def _rank(s: Selection) -> tuple[int, float]:
    """Smaller is better: the light on, then the newest."""
    return (0 if s.meta.get("light") == "on" else 1, -float(s.meta.get("ts") or 0.0))


def _by_calibration(
    usable: list[Selection], match: B.ZMatch, z: float, shape: tuple[int, ...]
) -> Selection | None:
    near = [s for s in usable if match(s.z, z)]
    if near:
        return min(near, key=lambda s: (*_rank(s), abs(s.z - z)))
    scored = [(coverage_at(match.cam, s.z, z, shape), s) for s in usable]
    ok = [(c, s) for c, s in scored if c >= _min_cover()]
    if not ok:
        return None
    best = max(ok, key=lambda p: (round(p[0], 3), tuple(-v for v in _rank(p[1]))))
    return Selection(best[1].meta, best[1].path, best[1].assessment, round(best[0], 3))


def _by_picture(
    usable: list[Selection], z: float, prev_id: str | None
) -> Selection | None:
    """Without a calibration the plate is followed on the picture from the baseline: keep the one in use."""
    for s in usable:
        if prev_id is not None and str(s.meta["id"]) == prev_id:
            return s
    return min(usable, key=lambda s: (abs(s.z - z), *_rank(s))) if usable else None


def coverage_at(cam: Any, z0: float, z1: float, shape: tuple[int, ...]) -> float:
    """The share of the plate as the camera sees it with the bed at Z `z1` that a reference taken at Z `z0` backs
    with real pixels (bed_part.warp_baseline's valid mask; geometry only, no picture)."""
    import numpy as np

    import bed_part

    shape = shape[:2]
    try:
        _, valid = bed_part.warp_baseline(np.zeros((*shape, 3), np.uint8), cam, z0, z1)
    except ValueError:
        return 0.0
    from vision_geometry import bed_mask

    surface = bed_mask(cam, z1, shape) > 0
    area = int(surface.sum())
    return float((valid & surface).sum()) / area if area else 0.0
