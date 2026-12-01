"""bed_reference_cli.py — `3d printer bed reference NAME`: list, --show, --check, --reset, --capture --heights (#789).

The owner can look at, check by hand and reset the empty-bed references the job watch compares against. Everything here
reads the SAME inventory the job watch selects from (`bed_refselect.inventory`: `bed_refs.assess` under the current
ledger and live identity, then `job_usable` and the picture hash), so a listing can never disagree with the comparison.

  (no mode)                         list: id, status (valid / unvalidated / invalid / incompatible / stale / revoked),
                                    the reasons, light and its verification, age, and whether the job watch may use it
  --show [--id ID | --z Z]          the raw reference image path, an overlay of the plate, Z requested and settled, light
        [--sheet [OUT.jpg]]         and its verification, captured time, validation pass/fail REASONS, hash, provenance,
                                    ledger generation; --sheet: a labelled contact sheet of the selection
  --check [--id ID | --z Z]         validate the pixels of the stored references (no printer, no camera, nothing moved);
        [--confirm-empty WHY]       records the validation (legacy records become schema 2); --confirm-empty is the OWNER'S
                                    word that the bed was empty (provenance owner-assumed, never automatic); exit 1 on a
                                    failed validation
  --reset --id ID | --z Z[,Z..] | --all [--plate P] [--light on|off] [--why TEXT] [--delete --yes]
                                    revoke the selected references only (ledger generation +1: every run in progress
                                    drops its cache on the next reading and is BLIND); files stay (--delete moves them to
                                    archive/, needs --yes; nothing is ever unlinked)
  --capture --heights Z1,Z2,...     one trip, light verified at every height, all or nothing (bed_reference_heights.py)

No printer or camera is touched by list / --show / --check / --reset. Numpy + OpenCV (pictures) via bed_state.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import bed_refs
import bed_refselect as RS
import bed_state as B
from errors import InputNotFound, InvalidArgument, UsageError

if TYPE_CHECKING:
    from printer_ops.bed import BedConfig
    from printer_ops.devices import Device

Z_SELECT_MM = 0.5  # `--z Z` selects the references taken within this many mm of Z
MIN_ID_CHARS = 4
MODE_FLAGS = ("show", "check", "reset")


# ---- arguments ----------------------------------------------------------------------------------


def z_arg(text: str) -> float | tuple[float, ...]:
    """`--z 10` -> 10.0; `--z 10,50` -> (10.0, 50.0) (only `--reset` takes a list)."""
    try:
        zs = tuple(float(p) for p in text.split(",") if p.strip() != "")
    except ValueError:
        zs = ()
    if not zs or not all(math.isfinite(z) for z in zs):
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a Z in mm (a number; a comma list for --reset)"
        )
    return zs[0] if len(zs) == 1 else zs


def add_arguments(ap: argparse.ArgumentParser) -> None:
    for flag in ("--show", "--check", "--reset", "--all", "--delete", "--yes"):
        ap.add_argument(flag, action="store_true")
    ap.add_argument("--id")
    ap.add_argument("--sheet", nargs="?", const="", default=None)
    ap.add_argument("--confirm-empty", dest="confirm_empty")
    ap.add_argument("--plate")
    ap.add_argument("--light", choices=("on", "off"))
    ap.add_argument("--why")
    ap.add_argument("--heights")


def mode_flags(args: argparse.Namespace) -> set[str]:
    """The options the chosen `reference` mode takes besides the common ones."""
    if args.show:
        return {"show", "id", "z", "sheet"}
    if args.check:
        return {"check", "id", "z", "confirm_empty"}
    if args.reset:
        return {"reset", "id", "z", "all", "plate", "light", "why", "delete", "yes"}
    if args.capture and args.heights is not None:
        return {"heights", "no_plate", "part_height", "confirm_empty"}
    return set()


def _usage(message: str, *steps: str) -> UsageError:
    return UsageError(
        message,
        command="printer bed",
        remediation=list(steps) or ["See `3d printer bed --help`."],
    )


def validate_modes(args: argparse.Namespace) -> None:
    """The mode flags are mutually exclusive (checked before any stray-flag error, so the message names the clash)."""
    modes = [m for m in (*MODE_FLAGS, "refresh", "capture") if getattr(args, m)]
    if len(modes) > 1:
        raise _usage(
            f"--{' and --'.join(modes)} contradict each other",
            "Pass one mode: list (none), --show, --check, --reset, --capture or --refresh.",
        )
    if args.heights is not None and not args.capture:
        raise _usage(
            "--heights goes with --capture",
            "3d printer bed reference NAME --capture --heights 10,50,100",
        )


def validate(args: argparse.Namespace) -> None:
    """Each mode takes only its own options (errors are structured); see `validate_modes` for the exclusivity."""
    if args.capture and args.heights is not None:
        _validate_heights(args)
    if args.show or args.check:
        _validate_pick(args)
    if isinstance(args.z, tuple) and not args.reset:
        raise _usage("--z takes one Z here (a comma list is for --reset)")
    if args.sheet is not None and not args.show:
        raise _usage("--sheet goes with --show")
    if args.confirm_empty is not None:
        _validate_confirm(args)
    if args.reset:
        _validate_reset(args)
    if args.capture and not str(args.confirm_empty or '').strip():
        raise _usage('--capture requires --confirm-empty WHY after physically clearing and inspecting the plate; '
                     'running capture or asking to print is not empty-bed confirmation')



def _validate_heights(args: argparse.Namespace) -> None:
    import bed_reference_heights

    for flag, value in (
        ("--from", args.from_file),
        ("--best-view", args.best_view),
        ("--z", args.z),
    ):
        if value is not None and value is not False:
            raise _usage(
                f"--heights and {flag} contradict each other",
                "--heights moves the bed through its own list of Zs.",
            )
    bed_reference_heights.parse_heights(args.heights)


def _validate_pick(args: argparse.Namespace) -> None:
    if args.id is not None and args.z is not None:
        raise _usage("--id and --z select differently: pass one")
    if isinstance(args.z, tuple):
        raise _usage("--z takes one Z here (a comma list is for --reset)")


def _validate_confirm(args: argparse.Namespace) -> None:
    if not (args.check or args.capture):
        raise _usage("--confirm-empty goes with --check or --capture")
    if not args.confirm_empty.strip():
        raise _usage(
            "--confirm-empty needs the reason: why do you say the bed was empty?",
            'e.g. --confirm-empty "I cleared the plate and looked"',
        )
    if args.check and args.id is None and args.z is None:
        raise _usage(
            "--confirm-empty vouches for the references you name: pass --id or --z",
            "Your word is never applied to every reference at once.",
        )


def _validate_reset(args: argparse.Namespace) -> None:
    scopes = [
        name
        for name, value in (("--id", args.id), ("--z", args.z), ("--all", args.all))
        if value is not None and value is not False  # a Z of 0.0 is a scope
    ]
    if len(scopes) != 1:
        raise _usage(
            "--reset needs exactly one scope: --id ID, --z Z[,Z..] or --all",
            "Examples: --reset --id 372b25a3 --why 'blurred'; --reset --z 10,50; --reset --all --why 'new plate'.",
        )
    if args.plate is not None and not bed_refs.PLATE_NAME.match(args.plate):
        raise InvalidArgument(
            "--plate",
            args.plate,
            ["a plate type name: letters, digits, _ . -"],
            command="printer bed",
        )
    if args.delete and not args.yes:
        raise _usage(
            "--delete needs --yes",
            "--delete moves the selected references (and their files) to archive/; nothing is unlinked.",
        )
    if args.yes and not args.delete:
        raise _usage("--yes goes with --delete")


# ---- dispatch -----------------------------------------------------------------------------------


def dispatch(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int | None:
    """Run the mode the flags chose; None for what `bed_state` still handles (--refresh, a plain --capture)."""
    if args.refresh:
        return None
    if args.show:
        return cmd_show(args, device, cfg)
    if args.check:
        return cmd_check(args, device, cfg)
    if args.reset:
        return cmd_reset(args, device, cfg)
    if args.capture:
        return cmd_heights(args, device, cfg) if args.heights is not None else None
    return cmd_list(args, device, cfg)


def _inventory(device: Device, cfg: BedConfig, now: float) -> list[RS.Entry]:
    got = RS.inventory(device, cfg, None, now)
    if isinstance(got, str):
        raise UsageError(
            f"{device.name}: {got}",
            command="printer bed",
            remediation=[
                "Repair or remove ledger/ledger.json in the printer's reference directory."
            ],
        )
    return got


def _narrow_by_id(out: list[RS.Entry], args: argparse.Namespace) -> list[RS.Entry]:
    out = [e for e in out if _id_matches(e, args.id)]
    if not out:
        raise _usage(
            f"no reference with id {args.id!r}",
            f"`3d printer bed reference {args_name(args)}` lists the ids.",
        )
    return out


def _narrow_by_z(out: list[RS.Entry], z: object) -> list[RS.Entry]:
    zs = z if isinstance(z, tuple) else (z,)
    return [
        e
        for e in out
        if any(abs(float(e.meta.get("z") or 0.0) - want) <= Z_SELECT_MM for want in zs)
    ]


def select(entries: Sequence[RS.Entry], args: argparse.Namespace) -> list[RS.Entry]:
    """The references `--id` / `--z` / `--plate` / `--light` name (all of them when nothing narrows it)."""
    out = list(entries)
    if args.id is not None:
        out = _narrow_by_id(out, args)
    if args.z is not None:
        out = _narrow_by_z(out, args.z)
    plate = getattr(args, "plate", None)
    if plate is not None:
        out = [
            e
            for e in out
            if str(e.meta.get("plate") or bed_refs.DEFAULT_PLATE) == plate
        ]
    light = getattr(args, "light", None)
    if light is not None:
        out = [e for e in out if e.meta.get("light") == light]
    return out


def args_name(args: argparse.Namespace) -> str:
    return str(getattr(args, "name", "NAME"))


def _id_matches(e: RS.Entry, wanted: str) -> bool:
    rid = str(e.assessment.id or "")
    return rid == wanted or (len(wanted) >= MIN_ID_CHARS and rid.startswith(wanted))


# ---- list ---------------------------------------------------------------------------------------


def entry_dict(e: RS.Entry, now: float, max_days: float | None) -> dict[str, Any]:
    """One reference as `--json` shows it: the record, its status under the ledger, and the job watch's verdict."""
    m = e.meta
    age = bed_refs.age_days(float(m.get("ts") or 0.0), now)
    val = m.get("validation") if isinstance(m.get("validation"), dict) else None
    return {
        **m,
        "id": e.assessment.id,
        "path": str(e.path),
        "age_days": None if age is None else round(age, 1),
        "stale": age is not None and max_days is not None and age > max_days,
        "status": e.assessment.status,
        "reasons": list(e.assessment.reasons),
        "ledger_generation": e.assessment.generation,
        "light_verified": bed_refs.light_verified(
            m.get("light_check") if isinstance(m.get("light_check"), dict) else None
        ),
        "validation_ok": None if val is None else val.get("ok"),
        "job_watch": {"usable": e.why_not is None, "why_not": e.why_not},
    }


def _stamp(ts: object) -> str:
    return (
        time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
        if isinstance(ts, (int, float)) and ts > 0
        else "unknown time"
    )


def list_line(d: dict[str, Any]) -> str:
    age = "" if d["age_days"] is None else f", {d['age_days']:.0f} d old"
    light = f"light {d.get('light', 'unknown')}" + (
        "" if d["light_verified"] else " (not verified)"
    )
    watch = "job watch: USABLE" if d["job_watch"]["usable"] else "job watch: not usable"
    return (
        f"{d['kind']:<8} Z {float(d['z']):6.1f}  {str(d['id']):<16} {d['status'].upper():<12} {_stamp(d.get('ts'))}"
        f"{age}  plate {d.get('plate', 'default')}, {light}  [{watch}]\n"
        f"    {d['path']}"
        + "".join(f"\n    - {r}" for r in d["reasons"])
        + (
            ""
            if d["job_watch"]["usable"] or d["reasons"]
            else f"\n    - {d['job_watch']['why_not']}"
        )
    )


def cmd_list(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int:
    now = time.time()
    entries = _inventory(device, cfg, now)
    rows = [entry_dict(e, now, cfg.reference_max_age_days) for e in entries]
    ledger = bed_refs.load_ledger(device.name)
    if args.json:
        print(json.dumps(rows, indent=1, default=str))
        return 0
    if not rows:
        print(
            f"no references for {device.name}; with the bed clear and the plate on: {bed_refs.fix_command(device.name)}"
        )
        return 0
    print("\n".join(list_line(r) for r in rows))
    print(
        f"ledger generation {ledger.generation}; {bed_refs.job_watch_note(device.name, plate=cfg.plate, max_age_days=cfg.reference_max_age_days, now=now)}"
    )
    return 0


# ---- show ---------------------------------------------------------------------------------------


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _or(value: object, fallback: str) -> object:
    return fallback if value is None else value


def _light_line(d: dict[str, Any], check: dict[str, Any] | None) -> str:
    return f"  light:       {d.get('light', 'unknown')}" + (
        f" — commanded {check.get('commanded')}, read on after the settle {check.get('verified_on')}, "
        f"picture lit {check.get('image_lit')}, printer has no light {check.get('unavailable')}"
        if check
        else " — never verified (legacy record)"
    )


def _validation_line(val: dict[str, Any] | None) -> str:
    if val is None:
        return "  validation:  not recorded"
    verdict = (
        "PASS"
        if val.get("ok")
        else "FAIL: " + "; ".join(map(str, val.get("reasons") or []))
    )
    return "  validation:  " + verdict + _metrics_text(val.get("metrics"))


def _provenance_line(prov: dict[str, Any] | None) -> str:
    if prov is None:
        return "  provenance:  none: nobody vouched the bed was empty"
    return f"  provenance:  {prov.get('empty_basis')} (method {prov.get('method')})" + (
        f": {prov['why']}" if prov.get("why") else ""
    )


def _parking_line(d: dict[str, Any]) -> str:
    from printer_ops.reference_conditions import proof_problem

    proof = _dict(d.get("capture_conditions"))
    why = proof_problem(proof)
    if why:
        return "  head park:   UNVERIFIED: " + why
    return (f"  head park:   XY {proof.get('park_xy')}, "
            f"before {_dict(proof.get('before')).get('position')}, "
            f"after {_dict(proof.get('after')).get('position')}; "
            f"frame sha256 {proof.get('frame_sha256')}")


def _show_text(d: dict[str, Any], overlay: str | None) -> str:
    val = _dict(d.get("validation")) if isinstance(d.get("validation"), dict) else None
    detail = _dict(d.get("z_detail"))
    check = (
        _dict(d.get("light_check")) if isinstance(d.get("light_check"), dict) else None
    )
    prov = _dict(d.get("provenance")) if isinstance(d.get("provenance"), dict) else None
    sha = _dict(d.get("image")).get("sha256")
    lines = [
        f"reference {d['id']}  {d['kind']} Z {float(d['z']):.1f}  {d['status'].upper()}",
        f"  image:       {d['path']}"
        + (f"  (sha256 {sha})" if sha else "  (legacy record: no hash recorded)"),
        f"  Z:           requested {detail.get('requested', '?')}, settled {_or(detail.get('settled'), 'not recorded')}"
        + (f" ({detail['source']})" if detail.get("source") else ""),
        _light_line(d, check),
        _parking_line(d),
        f"  captured:    {d.get('captured_at') or _stamp(d.get('ts'))}"
        + ("" if d["age_days"] is None else f" ({d['age_days']:.0f} d ago)"),
        _validation_line(val),
        _provenance_line(prov),
        f"  generation:  captured under {d.get('generation', 'unknown')}, ledger now {d.get('ledger_generation')}"
        + (f"; batch {d['batch']}" if d.get("batch") else ""),
        f"  status:      {d['status']}"
        + ("".join(f"\n               - {r}" for r in d["reasons"])),
        "  job watch:   "
        + (
            "usable"
            if d["job_watch"]["usable"]
            else f"NOT usable: {d['job_watch']['why_not']}"
        ),
    ]
    if overlay:
        lines.append(f"  overlay:     {overlay}")
    return "\n".join(lines)


def _metrics_text(metrics: object) -> str:
    if not isinstance(metrics, dict) or not metrics:
        return ""
    keep = (
        "view",
        "plate_px",
        "luma_p5",
        "luma_p50",
        "luma_p95",
        "clipped_share",
        "dark_share",
    )
    return " (" + ", ".join(f"{k} {metrics[k]}" for k in keep if k in metrics) + ")"


def cmd_show(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int:
    import bed_reference_show as show
    from printer_ops.bed import evidence_dir

    now = time.time()
    picked = select(_inventory(device, cfg, now), args)
    if not picked:
        raise _usage(
            f"no reference matches for {device.name}",
            f"`3d printer bed reference {device.name}` lists them.",
        )
    rows: list[dict[str, Any]] = []
    for e in picked:
        row = entry_dict(e, now, cfg.reference_max_age_days)
        if not e.path.is_file():
            raise InputNotFound(str(e.path), command="printer bed")
        row["overlay"] = str(
            show.overlay(
                e, evidence_dir() / f"reference-{e.assessment.id}-overlay.jpg", now
            )
        )
        rows.append(row)
    sheet = None
    if args.sheet is not None:
        target = (
            Path(args.sheet).expanduser()
            if args.sheet
            else evidence_dir() / f"reference-sheet-{device.name}.jpg"
        )
        sheet = str(show.contact_sheet(picked, target, now))
    if args.json:
        print(json.dumps({"references": rows, "sheet": sheet}, indent=1, default=str))
    else:
        print(
            "\n".join(_show_text(r, r["overlay"]) for r in rows)
            + (f"\ncontact sheet: {sheet}" if sheet else "")
        )
    return 0


# ---- check --------------------------------------------------------------------------------------


def _write_meta(path: Path, meta: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def check_one(
    device: Device,
    cfg: BedConfig,
    e: RS.Entry,
    ledger_generation: int,
    confirm: str | None,
    now: float,
) -> dict[str, Any]:
    """Validate the pixels of one stored reference and record it (the record becomes schema 2). Never says the bed was
    empty: only `confirm` (the owner's word) records provenance."""
    import bed_refcheck

    jpeg = e.path.read_bytes()
    img = B.decode_small(jpeg)
    z = float(e.meta["z"])
    _, surface, _ = B.build_masks(device, cfg, z, img.shape[:2])
    cam = B.camera_model(device, cfg)
    result = bed_refcheck.frame_validity(
        img, surface, B.z_match(device, cfg).picker_view(z) if cam is not None or cfg.views else None
    )
    lit = float(result.metrics.get("luma_p50", 0.0)) >= bed_refcheck.MIN_MEDIAN_LUMA
    meta = dict(e.meta)
    legacy = meta.get("schema") != bed_refs.SCHEMA
    validation = bed_refs.validation_record(
        result.ok, result.reasons, result.metrics, now
    )
    if legacy:
        prior = (
            meta.get("light")
            if meta.get("light") in bed_refs.LIGHT_STATES
            else bed_refs.LIGHT_UNKNOWN
        )
        meta.update(
            bed_refs.build_record(
                printer=device.name,
                printer_model=device.model,
                camera=B.camera_info(device, cfg, jpeg),
                jpeg=jpeg,
                z_requested=None,
                z_settled=None,
                z_source="legacy record: the settled Z was not recorded",
                light_check={
                    "commanded": None,
                    "verified_on": None,
                    "image_lit": lit,
                    "unavailable": False,
                },
                provenance=meta.get("provenance"),
                validation=validation,
                generation=ledger_generation,
                batch=None,
                now=now,
            )
        )
        # the old record's light is somebody's word from before the light was ever read back: it is kept as history
        # and is no longer the record's light, so a legacy reference never passes for a lit one
        meta["legacy_light"] = prior
        meta["light"] = bed_refs.LIGHT_UNKNOWN
    else:
        meta["validation"] = validation
        meta["light_check"] = {**(meta.get("light_check") or {}), "image_lit": lit}
    if confirm:
        meta["provenance"] = bed_refs.provenance("owner-assumed", "check", why=confirm)
    stem = e.path.name[: -len(".jpg")]
    _write_meta(e.path.with_name(stem + ".json"), meta)
    return {
        "id": meta["id"],
        "z": z,
        "ok": result.ok,
        "reasons": list(result.reasons),
        "metrics": result.metrics,
        "upgraded": legacy,
        "provenance_recorded": bool(confirm),
    }


def cmd_check(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int:
    now = time.time()
    picked = select(_inventory(device, cfg, now), args)
    if not picked:
        raise _usage(
            f"no reference matches for {device.name}",
            f"`3d printer bed reference {device.name}` lists them.",
        )
    generation = bed_refs.load_ledger(device.name).generation
    checks = [
        check_one(device, cfg, e, generation, args.confirm_empty, now) for e in picked
    ]
    after = {str(e.assessment.id): e for e in _inventory(device, cfg, now)}
    out = []
    for c in checks:
        row = entry_dict(after[str(c["id"])], now, cfg.reference_max_age_days)
        out.append(
            {
                **c,
                "status": row["status"],
                "status_reasons": row["reasons"],
                "job_watch": row["job_watch"],
            }
        )
    if args.json:
        print(json.dumps(out, indent=1, default=str))
    else:
        for c in out:
            print(_check_text(c))
    return 0 if all(c["ok"] for c in out) else 1


def _check_text(c: dict[str, Any]) -> str:
    head = f"reference {c['id']} Z {c['z']:.1f}: validation " + (
        "PASS" if c["ok"] else "FAIL: " + "; ".join(c["reasons"])
    )
    tail = f"  status {c['status']}" + "".join(
        f"\n    - {r}" for r in c["status_reasons"]
    )
    note = "  job watch: " + (
        "usable"
        if c["job_watch"]["usable"]
        else f"NOT usable: {c['job_watch']['why_not']}"
    )
    word = (
        "  recorded the owner's word that the bed was empty"
        if c["provenance_recorded"]
        else ""
    )
    return "\n".join(x for x in (head, tail, note, word) if x)


# ---- reset --------------------------------------------------------------------------------------


def cmd_reset(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int:
    now = time.time()
    picked = select(_inventory(device, cfg, now), args)
    if not picked:
        raise _usage(
            f"no reference matches this scope for {device.name}: nothing was reset",
            f"`3d printer bed reference {device.name}` lists them.",
        )
    scope: dict[str, Any] = {
        "id": args.id,
        "z": list(args.z) if isinstance(args.z, tuple) else args.z,
        "all": args.all,
        "plate": args.plate,
        "light": args.light,
    }
    res = bed_refs.reset_references(
        device.name,
        ids=[str(e.assessment.id) for e in picked],
        scope={k: v for k, v in scope.items() if v not in (None, False)},
        why=(args.why or "").strip(),
        now=now,
        delete=args.delete,
    )
    left = [e for e in _inventory(device, cfg, now) if e.why_not is None]
    zs = sorted({float(e.meta["z"]) for e in picked if e.meta.get("kind") == "plate"})
    out = {**res, "zs": zs, "still_usable": [str(e.assessment.id) for e in left]}
    if args.json:
        print(json.dumps(out, indent=1, default=str))
        return 0
    print(_reset_text(device, res, picked, left, zs))
    return 0


def _reset_text(
    device: Device,
    res: dict[str, Any],
    picked: Sequence[RS.Entry],
    left: Sequence[RS.Entry],
    zs: Sequence[float],
) -> str:
    what = ", ".join(
        f"{e.assessment.id} ({e.meta.get('kind')} Z {float(e.meta['z']):g})"
        for e in picked
    )
    lines = [
        f"{device.name}: revoked {len(res['revoked'])} reference(s): {what}",
        f"  ledger generation is now {res['generation']}: a job watch in progress drops these on its next reading",
        "  "
        + (
            "moved to archive/: " + ", ".join(res["archived"])
            if res["deleted"]
            else "the files were kept where they are (listed as revoked)"
        ),
    ]
    if left:
        have = ", ".join(f"Z {float(e.meta['z']):g}" for e in left)
        lines.append(
            f"  the job watch can still compare at: {have}; it is BLIND at any other Z"
        )
    else:
        where = ", ".join(f"{z:g}" for z in zs) or "every Z"
        lines.append(
            f"  the job watch is now BLIND (no evidence either way, nothing is cancelled for lack of a reference) at {where} "
            f"until a new valid lit reference is captured: `{bed_refs.fix_command(device.name)}`"
        )
    return "\n".join(lines)


# ---- capture --heights --------------------------------------------------------------------------


def cmd_heights(args: argparse.Namespace, device: Device, cfg: BedConfig) -> int:
    import bed_reference_heights as H

    res = H.capture_heights(
        device,
        cfg,
        H.parse_heights(args.heights),
        plate=not args.no_plate,
        part_height=args.part_height,
        confirm_empty=args.confirm_empty,
    )
    print(json.dumps(res, indent=1, default=str) if args.json else H.text(device, res))
    return 0 if res["published"] and res["view"]["restored"] else 1


__all__ = [
    "add_arguments",
    "dispatch",
    "entry_dict",
    "mode_flags",
    "select",
    "validate",
    "z_arg",
]
