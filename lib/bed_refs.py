"""bed_refs.py — which empty-bed reference stands for a frame, how old it is, and the journal of automatic
refreshes (issue #723, item 3). Stdlib only; the pixels stay in bed_state.py.

A reference is identified by (kind, plate type, light state, Z):
  plate type  `watch.bed.plate` of the printer (default `default`): a smooth and a textured plate look
              different; a reference of another plate type is judged against only as a last resort and then
              never makes the verdict `occupied`.
  light state `on` / `off` / `unknown`: whether the printer's light was on when the reference was taken
              (the `light` report of the bed check). A frame is judged against a reference of its own light
              state first; another light state is a fallback that is marked `reference_light_mismatch` and
              judged by the lighting-normalised compare (bed_norm.py).
  age         `ts`; older than `watch.bed.reference_max_age_days` (default 30) the reference is stale: an
              `occupied` against it is `unknown` with the command that takes a new one.

Files: `<kind>-z<Z>.json` (the legacy name: plate `default`, light `unknown`) and
`<kind>-z<Z>[-<plate>][-<light>].json`, each with its `.jpg` / `.volume.png` / `.surface.png` next to it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PLATE = "default"
LIGHT_ON, LIGHT_OFF, LIGHT_UNKNOWN = "on", "off", "unknown"
LIGHT_STATES = (LIGHT_ON, LIGHT_OFF, LIGHT_UNKNOWN)
PLATE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
REFERENCE_MAX_AGE_DAYS = 30.0


def light_state(report: Mapping[str, Any] | None) -> str:
    """`on` | `off` | `unknown` from the `light` of a bed verdict (printer_ops.bed_light.LightReport.to_dict):
    was the bed lit when the frame was taken?"""
    lit = (report or {}).get("on_for_frame")
    return LIGHT_ON if lit is True else LIGHT_OFF if lit is False else LIGHT_UNKNOWN


def light_unavailable(report: Mapping[str, Any] | None) -> bool:
    """Is there no light to switch for this printer (none found, or turned off by its config)? Then a frame
    is as lit as it can be and `light on` cannot be asked for."""
    r = report or {}
    skipped = str(r.get("skipped") or "")
    return not r.get("error") and (
        skipped.startswith("off by config") or (not r.get("found") and not skipped)
    )


def stem(
    kind: str, z: float, plate: str = DEFAULT_PLATE, light: str = LIGHT_UNKNOWN
) -> str:
    """File stem of a reference; the legacy name for the default plate and an unknown light."""
    return (
        f"{kind}-z{z:.1f}"
        + ("" if plate == DEFAULT_PLATE else f"-{plate}")
        + ("" if light == LIGHT_UNKNOWN else f"-{light}")
    )


def rank(
    ref_plate: str, ref_light: str, plate: str | None, light: str | None
) -> tuple[int, int]:
    """Sort key of a candidate reference (smaller is better): the plate type first (0 same, 1 another), then the
    light state (0 same, 1 one of them unknown, 2 another known state). `None` asks for no preference."""
    p = 0 if plate is None or ref_plate == plate else 1
    if light is None or light == ref_light:
        lt = 0
    elif LIGHT_UNKNOWN in (light, ref_light):
        lt = 1
    else:
        lt = 2
    return p, lt


def light_differs(ref_light: str, light: str) -> bool:
    """Are both light states known and different (a reference taken lit, a frame taken dark, or the reverse)?"""
    return LIGHT_UNKNOWN not in (ref_light, light) and ref_light != light


WALL_CLOCK_FROM = 946684800.0  # 2000-01-01: an earlier `ts` is not a time of day (0 = never recorded, 1.0 = a test)


def age_days(ts: float, now: float) -> float | None:
    """Age of a reference in days; None when its time was never recorded (ts 0, or not a wall-clock time)."""
    return None if ts < WALL_CLOCK_FROM else max(0.0, (now - ts) / 86400.0)


def refresh_command(printer: str) -> str:
    return f"3d printer bed reference {printer} --refresh"


@dataclass(frozen=True)
class Tags:
    """What a stored reference records besides its pixels: the plate type, the light state, and the owner's
    reason when it was stored on their word (`--assume-empty`)."""

    light: str = LIGHT_UNKNOWN
    plate: str = DEFAULT_PLATE
    assumed: str | None = None


@dataclass(frozen=True)
class JudgeContext:
    """What a verdict needs to know about the frame beyond its pixels: its light state, the plate type in
    use, and when a reference counts as stale (`max_age_days` None: never)."""

    light: str = LIGHT_UNKNOWN
    plate: str = DEFAULT_PLATE
    max_age_days: float | None = None
    now: float = field(default_factory=time.time)


def describe(
    ref_ts: float,
    ref_light: str,
    ref_plate: str,
    ref_path: Path,
    ctx: JudgeContext,
    assessment: Assessment | None = None,
    z: float | None = None,
) -> dict[str, Any]:
    """The `reference` block of a verdict: which reference it was judged against, its age, and why it may be
    unfit (`unfit`: another plate type or older than the limit). With an `assessment` it also says which record
    it is (`id`, `generation`) and its `status`/`reasons` (an `unvalidated` reference is judged, but flagged)."""
    age = age_days(ref_ts, ctx.now)
    stale = age is not None and ctx.max_age_days is not None and age > ctx.max_age_days
    block: dict[str, Any] = {
        "path": str(ref_path),
        "z": z,
        "ts": ref_ts,
        "plate": ref_plate,
        "light": ref_light,
        "age_days": None if age is None else round(age, 1),
        "stale": stale,
        "other_plate": ref_plate != ctx.plate,
    }
    if assessment is not None:
        block.update(
            id=assessment.id,
            status=assessment.status,
            reasons=list(assessment.reasons),
            generation=assessment.generation,
        )
    return block


def unfit_reason(
    info: Mapping[str, Any], ctx: JudgeContext, printer: str
) -> str | None:
    """Why `occupied` against this reference is not to be trusted (stale, or taken with another plate), or None."""
    why = []
    if info.get("stale"):
        why.append(
            f"the reference is {info['age_days']:.0f} days old (watch.bed.reference_max_age_days: "
            f"{ctx.max_age_days:g})"
        )
    if info.get("other_plate"):
        why.append(
            f"the reference is of plate type '{info['plate']}', this printer's plate is '{ctx.plate}'"
        )
    if not why:
        return None
    return f"{' and '.join(why)}; take a new one with the owner's confirmation: `{refresh_command(printer)}`"


# ---- may a frame become the reference? ------------------------------------------------------


def refresh_refusal(verdict: Mapping[str, Any], view_min: float) -> str | None:
    """Why the bed check `verdict` (a fresh frame, from `bed_state.status_view`) is not good enough to become
    the reference, or None: a CONFIDENT `clear` with the plate on, in a good view (`view_min` of the plate in
    the frame, `watch.bed.auto_view_min`), with the printer's light on (or no light to switch)."""
    if verdict.get("bed") != "clear" or verdict.get("plate") != "present":
        return f"the bed check says bed {verdict.get('bed')}, plate {verdict.get('plate')}, not clear with the plate on"
    metrics = verdict.get("metrics") or {}
    seen = metrics.get("bed_in_view")
    if isinstance(seen, (int, float)) and seen < view_min:
        return f"only {seen:.0%} of the plate is in the camera's view (needs {view_min:.0%})"
    light = verdict.get("light")
    if light_state(light) != LIGHT_ON and not light_unavailable(light):
        text = (light or {}).get("text") if isinstance(light, Mapping) else None
        return f"the frame was not taken with the light on ({text or 'light state unknown'})"
    return None


# ---- the journal of refreshes -----------------------------------------------------------------


def journal_path(printer: str) -> Path:
    from cli.paths import state_dir

    return state_dir() / "bed" / f"{printer}.refs.log"


def journal_refresh(
    printer: str,
    *,
    why: str,
    z: float | None,
    light: str,
    verdict: str,
    now: float | None = None,
    mode: str = "auto",
) -> Path:
    """Append one JSON line: when, why, at which Z, with which light, the verdict that allowed it."""
    path = journal_path(printer)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "ts": time.time() if now is None else now,
        "mode": mode,
        "why": why,
        "z": z,
        "light": light,
        "verdict": verdict,
    }
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")
    return path


# ---- schema 2: a reference is a validated record, not a bare JPEG (issue #789) ---------------------------
#
# Final API for the job watch (S3) and the CLI (S4); everything here is stdlib and reads no pixels:
#
#   assess(meta, ledger, live) -> Assessment           the ONE status of a stored record
#   usable_for_comparison(a) -> bool                   only `valid` may be compared by the job watch
#   receipt(meta, a, *, path, coverage=None, observable=None, light_required=True) -> dict
#   load_ledger(printer, refs_dir=None) -> Ledger      generation + revoked ids + resets + batches
#   reset_references(printer, *, ids, scope, why, now, delete=False, refs_dir=None) -> dict
#   record_batch(printer, batch_id, ids, now, refs_dir=None) -> None
#   archive_reference_files(refs_dir, stem, *, why, now) -> list[Path]   move <stem>.* to archive/, never unlink
#   reference_ids(refs_dir) -> dict[str, str]          id -> stem of the stored references
#   is_reference_file(path) -> bool                    the `<kind>-z...json` meta files; ledger/ and archive/ are not
#   provenance(basis, method, *, why=None, evidence=None) -> dict
#   validation_record(ok, reasons, metrics, now) -> dict
#   light_for_record(report, image_lit) -> (light state, light_check dict)
#   build_record(...) -> dict                          the schema-2 keys a capture adds to the legacy ones
#
# Record keys added to the legacy `kind, z, ts, roi_source, width, height, volume_share, surface_share, plate,
# light` (the legacy keys keep their meaning; `z` stays the number the legacy code reads):
#   schema 2, id (sha256 of the JPEG, 16 hex), printer, printer_model, camera {fingerprint, calibration,
#   image_width, image_height}, image {sha256, bytes}, captured_at (ISO UTC), z_detail {requested, settled,
#   source}, light_check {commanded, verified_on, image_lit, unavailable}, provenance {empty_basis, method,
#   why?, evidence?}, validation {ok, reasons, validated_at, validator, metrics}, generation, batch.
#
# Metadata and brightness NEVER prove the bed was empty: `validation` says the picture is USABLE (plate in view,
# lit, not clipped); `provenance` says who vouched the bed was clear (`verified-clear` = a confident clear verdict
# of the bed check, `owner-assumed` = the owner's word with WHY, `operator-capture` = the operator ran the
# capture on a bed they cleared). Without it a reference is at best `unvalidated`.

SCHEMA = 2
VALID, UNVALIDATED, INVALID, INCOMPATIBLE, STALE, REVOKED = (
    "valid",
    "unvalidated",
    "invalid",
    "incompatible",
    "stale",
    "revoked",
)
STATUSES = (VALID, UNVALIDATED, INVALID, INCOMPATIBLE, STALE, REVOKED)
PRECEDENCE = (
    REVOKED,
    INCOMPATIBLE,
    STALE,
    INVALID,
    UNVALIDATED,
)  # the status shown when several apply
EMPTY_BASES = ("verified-clear", "owner-assumed", "operator-capture")
VALIDATOR_VERSION = 2
LEDGER_SCHEMA = 1
REFERENCE_FILE = re.compile(r"^(plate|noplate)-z.+\.json$")


class LedgerError(ValueError):
    """The ledger file exists but cannot be understood: callers fail closed (no reference is trusted)."""


def is_reference_file(path: Path) -> bool:
    """A reference meta file (`plate-z200.0.json`): not a directory, not `calibration.json`, not a sidecar."""
    return REFERENCE_FILE.match(path.name) is not None and path.is_file()


def image_sha256(jpeg: bytes) -> str:
    return hashlib.sha256(jpeg).hexdigest()


def reference_id(jpeg: bytes) -> str:
    return image_sha256(jpeg)[:16]


def provenance(
    basis: str, method: str, *, why: str | None = None, evidence: Any = None
) -> dict[str, Any]:
    """Who vouched the bed was empty. `owner-assumed` needs WHY; `evidence` is whatever backs it (a verdict)."""
    if basis not in EMPTY_BASES:
        raise ValueError(
            f"empty-bed basis {basis!r} is none of {', '.join(EMPTY_BASES)}"
        )
    reason = (why or "").strip()
    if basis == "owner-assumed" and not reason:
        raise ValueError("owner-assumed needs the owner's reason (WHY)")
    out: dict[str, Any] = {"empty_basis": basis, "method": method}
    if reason:
        out["why"] = reason
    if evidence is not None:
        out["evidence"] = evidence
    return out


def validation_record(
    ok: bool, reasons: Sequence[str], metrics: Mapping[str, Any], now: float
) -> dict[str, Any]:
    """The `validation` block (what bed_refcheck.frame_validity said about the picture)."""
    return {
        "ok": bool(ok),
        "reasons": list(reasons),
        "validated_at": now,
        "validator": VALIDATOR_VERSION,
        "metrics": dict(metrics),
    }


def light_for_record(
    report: Mapping[str, Any] | None, image_lit: bool | None
) -> tuple[str, dict[str, Any]]:
    """(the light state to record, the `light_check`). A light is `on` only when the picture is lit AND the
    printer's light object was READ as on after the settle; a light that was only commanded is `unknown`."""
    state = light_state(report)
    verified = None if report is None else report.get("verified_on")
    check = {
        "commanded": None if report is None else bool(report.get("switched")),
        "verified_on": verified if isinstance(verified, bool) else None,
        "image_lit": image_lit,
        "unavailable": light_unavailable(report),
    }
    if state == LIGHT_ON and not (check["verified_on"] is True and image_lit is True):
        state = LIGHT_UNKNOWN
    return state, check


def light_verified(check: Mapping[str, Any] | None) -> bool:
    """Was the frame lit by the picture AND the light read on after the settle (or the printer has no light)?"""
    if not isinstance(check, Mapping):
        return False
    return check.get("image_lit") is True and (
        check.get("verified_on") is True or check.get("unavailable") is True
    )


def build_record(
    *,
    printer: str,
    printer_model: str | None,
    camera: Mapping[str, Any],
    jpeg: bytes,
    z_requested: float | None,
    z_settled: float | None,
    z_source: str,
    light_check: Mapping[str, Any],
    provenance: Mapping[str, Any] | None,
    validation: Mapping[str, Any],
    generation: int,
    batch: str | None,
    now: float,
) -> dict[str, Any]:
    """The schema-2 keys of a new record (the caller adds the legacy ones: kind, z, ts, plate, light, ...)."""
    sha = image_sha256(jpeg)
    rec: dict[str, Any] = {
        "schema": SCHEMA,
        "id": sha[:16],
        "printer": printer,
        "printer_model": printer_model,
        "camera": dict(camera),
        "image": {"sha256": sha, "bytes": len(jpeg)},
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "z_detail": {
            "requested": z_requested,
            "settled": z_settled,
            "source": z_source,
        },
        "light_check": dict(light_check),
        "validation": dict(validation),
        "generation": generation,
        "batch": batch,
    }
    if provenance is not None:
        rec["provenance"] = dict(provenance)
    return rec


# ---- the ledger -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Ledger:
    """`<refs_dir>/ledger/ledger.json`: `generation` counts resets; `revoked` {id: {ts, why, scope}}; `resets`
    the journal of resets; `batches` {batch id: {ts, ids}} of multi-height captures."""

    printer: str
    generation: int = 0
    revoked: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    resets: tuple[Mapping[str, Any], ...] = ()
    batches: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


def _refs_dir(printer: str, refs_dir: Path | str | None) -> Path:
    if refs_dir is not None:
        return Path(refs_dir)
    from printer_ops.bed import refs_dir as default_dir

    return Path(default_dir(printer))


def ledger_path(printer: str, refs_dir: Path | str | None = None) -> Path:
    return _refs_dir(printer, refs_dir) / "ledger" / "ledger.json"


def load_ledger(printer: str, refs_dir: Path | str | None = None) -> Ledger:
    """The printer's ledger (empty when there is none); LedgerError when the file is unreadable."""
    path = ledger_path(printer, refs_dir)
    if not path.is_file():
        return Ledger(printer)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        gen, revoked = doc["generation"], doc["revoked"]
        if (
            doc.get("schema") != LEDGER_SCHEMA
            or isinstance(gen, bool)
            or not isinstance(gen, int)
            or gen < 0
        ):
            raise ValueError("schema or generation")
        if not isinstance(revoked, dict) or not all(
            isinstance(v, dict) for v in revoked.values()
        ):
            raise ValueError("revoked")
        batches = doc.get("batches", {})
        resets = doc.get("resets", [])
        if not isinstance(batches, dict) or not isinstance(resets, list):
            raise ValueError("batches or resets")
        return Ledger(printer, gen, revoked, tuple(resets), batches)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LedgerError(f"{path}: {exc}") from exc


@contextmanager
def _ledger_lock(printer: str, refs_dir: Path | str | None) -> Iterator[None]:
    import fcntl

    d = ledger_path(printer, refs_dir).parent
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextmanager
def _capture_lock(refs_dir: Path) -> Iterator[None]:
    """The lock a capture holds while it publishes the sibling files of a reference (bed_state.store_reference)."""
    import fcntl

    refs_dir.mkdir(parents=True, exist_ok=True)
    with open(refs_dir / ".capture.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _write_ledger(led: Ledger, refs_dir: Path | str | None) -> None:
    path = ledger_path(led.printer, refs_dir)
    doc = {
        "schema": LEDGER_SCHEMA,
        "printer": led.printer,
        "generation": led.generation,
        "revoked": dict(led.revoked),
        "resets": list(led.resets),
        "batches": dict(led.batches),
    }
    tmp = path.with_name(f"ledger.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def reference_ids(refs_dir: Path | str) -> dict[str, str]:
    """{id: stem} of the references stored in `refs_dir` (a legacy record's id is the hash of its JPEG)."""
    out: dict[str, str] = {}
    for meta in sorted(Path(refs_dir).glob("*.json")):
        if not is_reference_file(meta):
            continue
        stem = meta.name[: -len(".json")]
        try:
            rid = json.loads(meta.read_text(encoding="utf-8")).get("id")
            if not isinstance(rid, str):
                rid = reference_id(meta.with_name(stem + ".jpg").read_bytes())
        except (OSError, ValueError, AttributeError):
            continue
        out[rid] = stem
    return out


def archive_reference_files(
    refs_dir: Path | str, stem: str, *, why: str, now: float
) -> list[Path]:
    """Move every file of the reference `stem` (`<stem>.json`, `.jpg`, masks) to `archive/<ts>-<stem>/` with a
    note of why. Nothing is ever unlinked: a replaced, reset or deleted reference stays recoverable."""
    import glob

    d = Path(refs_dir)
    files = [p for p in sorted(d.glob(glob.escape(stem) + ".*")) if p.is_file()]
    if not files:
        return []
    base = d / "archive" / f"{int(now)}-{stem}"
    n = 1
    while base.exists():
        base = d / "archive" / f"{int(now)}-{stem}-{n}"
        n += 1
    base.mkdir(parents=True)
    moved = []
    for f in files:
        os.replace(f, base / f.name)
        moved.append(base / f.name)
    note = {"stem": stem, "why": why, "ts": now, "files": [p.name for p in moved]}
    (base / "archived.json").write_text(json.dumps(note, indent=1), encoding="utf-8")
    return moved


def _archive_deleted(
    d: Path, stems: Mapping[str, str], chosen: Sequence[str], why: str, now: float
) -> list[str]:
    archived: list[str] = []
    for rid in chosen:
        if rid in stems:
            moved = archive_reference_files(
                d, stems[rid], why=f"deleted: {why}", now=now
            )
            archived += [str(p) for p in moved]
    return archived


def reset_references(
    printer: str,
    *,
    ids: Sequence[str],
    scope: Mapping[str, Any],
    why: str,
    now: float,
    delete: bool = False,
    refs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Revoke the references `ids` (selected by the caller from `scope`), bump the ledger generation and journal
    it. The files stay where they are (the listing shows them `revoked`); `delete=True` moves them to `archive/`
    (never unlinked). Every active job cache sees the new generation on its next reading and fails closed."""
    chosen = tuple(dict.fromkeys(ids))
    if not chosen:
        raise ValueError("a reset needs at least one reference id")
    d = _refs_dir(printer, refs_dir)
    with _ledger_lock(printer, refs_dir):
        led = load_ledger(printer, refs_dir)
        fresh = [i for i in chosen if i not in led.revoked]
        generation = led.generation + 1
        mark = {"ts": now, "why": why, "scope": dict(scope)}
        revoked = {**led.revoked, **dict.fromkeys(fresh, mark)}
        entry = {
            "ts": now,
            "scope": dict(scope),
            "why": why,
            "ids": list(chosen),
            "generation": generation,
        }
        _write_ledger(
            Ledger(printer, generation, revoked, (*led.resets, entry), led.batches),
            refs_dir,
        )
    with _capture_lock(d):  # a capture publishing under a stem must not interleave with the archive of that stem
        stems = reference_ids(d)  # read under the lock: an id a capture just replaced is no longer there
        archived = _archive_deleted(d, stems, chosen, why, now) if delete else []
    journal_refresh(
        printer,
        why=why or "reset",
        z=None,
        light=str(scope.get("light") or "any"),
        verdict=f"reset {json.dumps(dict(scope), sort_keys=True, default=str)}: {len(chosen)} reference(s)",
        now=now,
        mode="reset",
    )
    return {
        "generation": generation,
        "revoked": list(chosen),
        "already_revoked": [i for i in chosen if i not in fresh],
        "unknown": [i for i in chosen if i not in stems],
        "archived": archived,
        "deleted": delete,
    }


def record_batch(
    printer: str,
    batch_id: str,
    ids: Sequence[str],
    now: float,
    refs_dir: Path | str | None = None,
) -> None:
    """Note in the ledger which references one multi-height capture published (all or nothing)."""
    with _ledger_lock(printer, refs_dir):
        led = load_ledger(printer, refs_dir)
        batches = {**led.batches, batch_id: {"ts": now, "ids": list(ids)}}
        _write_ledger(
            Ledger(printer, led.generation, led.revoked, led.resets, batches), refs_dir
        )


# ---- the status of a stored record ----------------------------------------------------------------


@dataclass(frozen=True)
class LiveIdentity:
    """What the printer/camera is NOW, to compare a record with. A None field is not checked (the idle bed path
    knows no camera fingerprint); `image_size` is the camera's native (width, height)."""

    printer: str
    plate: str | None = None
    camera_fingerprint: str | None = None
    image_size: tuple[int, int] | None = None
    max_age_days: float | None = None
    now: float = field(default_factory=time.time)


@dataclass(frozen=True)
class Assessment:
    """`status` (one of STATUSES), every `reasons` entry that applies, the record's `id` and the ledger
    `generation` it was assessed under (a job cache made under another generation must be assessed again)."""

    status: str
    reasons: tuple[str, ...]
    id: str | None
    generation: int | None


def usable_for_comparison(a: Assessment) -> bool:
    return a.status == VALID


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _identity_problems(
    meta: Mapping[str, Any], live: LiveIdentity
) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    printer = meta.get("printer")
    if isinstance(printer, str) and printer != live.printer:
        out.append((INCOMPATIBLE, f"taken for printer {printer}, not {live.printer}"))
    plate = str(meta.get("plate") or DEFAULT_PLATE)
    if live.plate is not None and plate != live.plate:
        out.append(
            (
                INCOMPATIBLE,
                f"taken with plate type {plate}, the printer uses {live.plate}",
            )
        )
    cam = _mapping(meta.get("camera"))
    fp = cam.get("fingerprint")
    if (
        isinstance(fp, str)
        and live.camera_fingerprint is not None
        and fp != live.camera_fingerprint
    ):
        out.append(
            (
                INCOMPATIBLE,
                "the camera or its calibration is not the one it was taken with",
            )
        )
    size = (cam.get("image_width"), cam.get("image_height"))
    if (
        live.image_size is not None
        and None not in size
        and size != tuple(live.image_size)
    ):
        was, now = f"{size[0]}x{size[1]}", f"{live.image_size[0]}x{live.image_size[1]}"
        out.append((INCOMPATIBLE, f"taken at {was}, the camera now sends {now}"))
    return out


def _age_problems(meta: Mapping[str, Any], live: LiveIdentity) -> list[tuple[str, str]]:
    ts = meta.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return []
    age = age_days(float(ts), live.now)
    if age is not None and live.max_age_days is not None and age > live.max_age_days:
        return [(STALE, f"{age:.0f} days old (limit {live.max_age_days:g})")]
    return []


def _provenance_problems(meta: Mapping[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    prov = _mapping(meta.get("provenance"))
    basis = prov.get("empty_basis")
    if basis not in EMPTY_BASES:
        out.append(
            (UNVALIDATED, "no empty-bed provenance (who vouched the bed was clear)")
        )
    elif basis == "owner-assumed" and not str(prov.get("why") or "").strip():
        out.append((UNVALIDATED, "owner-assumed without the owner's reason"))
    return out


def _record_problems(meta: Mapping[str, Any]) -> list[tuple[str, str]]:
    if meta.get("schema") != SCHEMA:
        return [
            (
                UNVALIDATED,
                "legacy record: its picture was never validated and nobody vouched the bed was empty "
                "(`reference --check --confirm-empty WHY`)",
            )
        ]
    from printer_ops.reference_conditions import record_problems

    out: list[tuple[str, str]] = []
    val = meta.get("validation")
    if not isinstance(val, Mapping):
        out.append((UNVALIDATED, "no validation recorded"))
    elif val.get("ok") is not True:
        reasons = val.get("reasons")
        failed = (
            [str(r) for r in reasons]
            if isinstance(reasons, list) and reasons
            else ["validation failed"]
        )
        out += [(INVALID, r) for r in failed]
    out.extend(_provenance_problems(meta))
    out.extend((UNVALIDATED, why) for why in record_problems(meta))
    return out


def assess(meta: Mapping[str, Any], ledger: Ledger, live: LiveIdentity) -> Assessment:
    """The status of one stored record: pure, no pixels. See PRECEDENCE for which status shows when several
    apply; `reasons` lists them all. Only `valid` may be compared by the job watch."""
    rid = meta.get("id") if isinstance(meta.get("id"), str) else None
    problems: list[tuple[str, str]] = []
    if rid is not None and rid in ledger.revoked:
        why = str(ledger.revoked[rid].get("why") or "").strip()
        problems.append((REVOKED, f"revoked by a reset{': ' + why if why else ''}"))
    problems += _identity_problems(meta, live)
    problems += _age_problems(meta, live)
    problems += _record_problems(meta)
    if not problems:
        return Assessment(VALID, (), rid, ledger.generation)
    status = min(problems, key=lambda p: PRECEDENCE.index(p[0]))[0]
    return Assessment(status, tuple(r for _, r in problems), rid, ledger.generation)


def receipt(
    meta: Mapping[str, Any],
    a: Assessment,
    *,
    path: Path | str,
    coverage: float | None = None,
    observable: float | None = None,
    light_required: bool = True,
) -> dict[str, Any]:
    """What a reading says about the reference it used (goes into the numbers, the run dir's `baseline.json` and
    finding.json): which record and image, its Z (requested and settled), light and its verification, when it
    was taken, provenance, validation reasons, the ledger generation it was assessed under and how much of the
    plate it backed (`coverage`) / how much of the footprint could show a change (`observable`)."""
    detail, val = _mapping(meta.get("z_detail")), _mapping(meta.get("validation"))
    check = (
        meta.get("light_check")
        if isinstance(meta.get("light_check"), Mapping)
        else None
    )
    prov = (
        meta.get("provenance") if isinstance(meta.get("provenance"), Mapping) else None
    )
    verified = light_verified(check)
    out: dict[str, Any] = {
        "id": a.id,
        "status": a.status,
        "generation": a.generation,
        "captured_generation": meta.get("generation"),
        "image": str(path),
        "sha256": _mapping(meta.get("image")).get("sha256"),
        "z": meta.get("z"),
        "z_requested": detail.get("requested"),
        "z_settled": detail.get("settled"),
        "light": meta.get("light", LIGHT_UNKNOWN),
        "light_check": None if check is None else dict(check),
        "light_verified": verified,
        "ts": meta.get("ts"),
        "captured_at": meta.get("captured_at"),
        "capture_conditions": meta.get("capture_conditions"),
        "plate": str(meta.get("plate") or DEFAULT_PLATE),
        "provenance": None if prov is None else dict(prov),
        "validation_ok": val.get("ok"),
        "validation_reasons": list(val.get("reasons") or []),
        "batch": meta.get("batch"),
        "coverage": coverage,
        "observable": observable,
    }
    if light_required and not verified:
        out["light_warning"] = (
            "the reference's light was not verified on after the settle"
        )
    return out


# ---- what the job watch may compare against --------------------------------------------------------


def stored_records(refs_dir: Path | str) -> list[tuple[dict[str, Any], Path]]:
    """Every stored reference record of `refs_dir` as (meta, its JPEG path); a legacy record gets its `id` from
    its picture. Unreadable records are skipped. The one inventory `list`, `show` and the job watch all use."""
    out: list[tuple[dict[str, Any], Path]] = []
    for meta_path in sorted(Path(refs_dir).glob("*.json")):
        if not is_reference_file(meta_path):
            continue
        jpg = meta_path.with_name(meta_path.name[: -len(".json")] + ".jpg")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or meta.get("kind") not in (
                "plate",
                "noplate",
            ):
                continue
            if not isinstance(meta.get("id"), str):
                meta = {**meta, "id": reference_id(jpg.read_bytes())}
        except (OSError, ValueError):
            continue
        out.append((meta, jpg))
    return out


def picture_problem(meta: Mapping[str, Any], jpeg: bytes) -> str | None:
    """Why the stored picture is not the one the record was validated for (its hash changed), or None."""
    want = _mapping(meta.get("image")).get("sha256")
    if isinstance(want, str) and want != image_sha256(jpeg):
        return "the stored picture changed since it was validated (hash differs)"
    return None


def job_usable(meta: Mapping[str, Any], a: Assessment) -> bool:
    """May the JOB WATCH compare against this record? `valid` (never legacy, stale, unvalidated, revoked,
    incompatible or failed validation) AND lit: the picture is lit and the light was read on after the settle
    (or the printer has no light). A reference of an unknown light is no evidence."""
    return usable_for_comparison(a) and light_verified(
        _mapping(meta.get("light_check"))
    )


def fix_command(printer: str, z: float | None = None) -> str:
    heights = "Z1,Z2" if z is None else f"{z:.0f}"
    return (f"3d printer bed reference {printer} --capture --heights {heights} "
            '--confirm-empty "I cleared and inspected the plate"')


def _split_plate_records(
    d: Path, ledger: Ledger, live: LiveIdentity
) -> tuple[list[tuple[dict[str, Any], Assessment]], dict[str, int]]:
    """The plate records the job watch may compare against, and a count of the others by status."""
    usable: list[tuple[dict[str, Any], Assessment]] = []
    counts: dict[str, int] = {}
    for meta, _ in stored_records(d):
        if meta.get("kind") != "plate":
            continue
        a = assess(meta, ledger, live)
        if job_usable(meta, a):
            usable.append((meta, a))
        else:
            key = a.status if a.status != VALID else "unlit"
            counts[key] = counts.get(key, 0) + 1
    return usable, counts


def job_watch_note(
    printer: str,
    *,
    plate: str | None = None,
    max_age_days: float | None = None,
    now: float | None = None,
    refs_dir: Path | str | None = None,
) -> str:
    """One line for the preflight / the start of a job watch: which stored references the camera comparison
    will be made against, or that it will be BLIND (no evidence either way) and the command that fixes it."""
    d = _refs_dir(printer, refs_dir)
    try:
        ledger = load_ledger(printer, d)
    except LedgerError as exc:
        return (
            f"job watch camera: BLIND, the reference ledger is unreadable ({exc}); "
            f"fix it, then `{fix_command(printer)}`"
        )
    live = LiveIdentity(
        printer, plate, None, None, max_age_days, time.time() if now is None else now
    )
    usable, counts = _split_plate_records(d, ledger, live)
    if usable:
        zs = ", ".join(
            f"{float(m['z']):g}"
            for m, _ in sorted(usable, key=lambda p: float(p[0]["z"]))
        )
        newest = max(usable, key=lambda p: float(p[0].get("ts") or 0))[0]
        return (
            f"job watch camera: compares against {len(usable)} valid lit reference(s) at Z {zs} "
            f"(newest id {newest['id']}, generation {ledger.generation}); a Z none of them covers is BLIND"
        )
    have = ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "none stored"
    return f"job watch camera: BLIND (no valid lit reference: {have}); fix: `{fix_command(printer)}`"
