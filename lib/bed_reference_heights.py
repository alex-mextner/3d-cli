"""bed_reference_heights.py — `3d printer bed reference NAME --capture --heights Z1,Z2,...` (issue #789).

One trip of the bed through several toolhead Zs (the guarded Z-only moves of `bed_view.excursion`: idle, homed,
writable printers only; the lock, the displaced-Z marker and the restore in a `finally`), the printer's light switched on
ONCE and READ back as on at every height, one fresh camera frame per height. Nothing is written during the trip.

Then every frame is checked on its own: the plate is in the camera's view at the Z the printer SETTLED at (read after the
move and the settle), the camera is not frozen, the picture is lit / not clipped / shows the plate (`bed_refcheck`), the
light was read on. If ANY height fails nothing is published and the report says which height and why (all or nothing);
otherwise the whole set is published together (staged beside the others and renamed in; a failure while publishing puts
the replaced references back) and the ledger records the batch.

Provenance requires explicit --confirm-empty after physical inspection. Running capture alone does not establish emptiness.

The printer and the camera are injected so the tests never touch a real one. Numpy + OpenCV via `bed_state`.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import bed_refs
import bed_state as B
from errors import UsageError
from printer_ops.bed import AUTO_VIEW_SETTLE_S
from printer_ops.bed_light import LightSession, write_block

if TYPE_CHECKING:
    from printer_ops.bed import BedConfig
    from printer_ops.devices import Device

MAX_HEIGHTS = 12
SETTLE_TOL_MM = 0.5  # the toolhead Z the printer reports after the settle may differ this much from the request


def parse_heights(text: str) -> list[float]:
    """`10,50,100` -> [10.0, 50.0, 100.0]; a finite, non-negative, distinct list of at most MAX_HEIGHTS."""
    from errors import InvalidArgument

    try:
        zs = [float(p) for p in text.split(",") if p.strip() != ""]
    except ValueError:
        zs = []
    ok = (
        bool(zs)
        and all(z == z and abs(z) != float("inf") and z >= 0 for z in zs)
        and len(set(zs)) == len(zs)
    )
    if not ok or len(zs) > MAX_HEIGHTS:
        raise InvalidArgument(
            "--heights",
            text,
            [
                f"1 to {MAX_HEIGHTS} distinct toolhead Zs in mm, comma separated: --heights 10,50,100"
            ],
            command="printer bed",
        )
    return zs


def _refuse_hidden(device: Device, cfg: BedConfig, heights: Sequence[float]) -> None:
    match = B.z_match(device, cfg)
    th = B.thresholds_for(cfg)
    hidden = [(z, B.out_of_view(match, z, th)) for z in heights]
    bad = [f"Z {z:g}: {why}" for z, why in hidden if why is not None]
    if bad:
        raise UsageError(
            f"{device.name}: the camera cannot see the plate at some of the heights, nothing was moved: "
            + "; ".join(bad),
            command="printer bed",
            remediation=[
                "Pick toolhead Zs where the camera sees the plate (`3d printer bed reference NAME` lists them)."
            ],
        )


def _trip(
    device: Device,
    cfg: BedConfig,
    heights: Sequence[float],
    adapter: Any,
    camera: Any,
    part_height: float | None,
    sleep: Callable[[float], None],
    settle_s: float,
    guard: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """(one frame per height, the light report, how the trip went). Nothing is stored."""
    import bed_view

    m = bed_view.read_motion(adapter)
    limits = bed_view._may_move(device, adapter, cfg, m, part_height)
    if not isinstance(limits, bed_view.Limits):
        raise UsageError(
            f"{device.name}: no references captured, nothing was moved: {limits}",
            command="printer bed",
            remediation=[
                "`--capture --heights` needs an idle (idle / complete / cancelled), homed, writable printer."
            ],
        )
    light = LightSession(
        adapter,
        cfg.light,
        note="the reference frames",
        blocked=write_block(device),
        sleep=sleep,
    )
    shots: list[dict[str, Any]] = []
    stopped: str | None = None
    with light:
        with bed_view.excursion(device, adapter, m, limits) as trip:
            light.on()  # before the first move: its settle overlaps the Z travel
            for z in heights:
                try:
                    trip.go(z)
                except bed_view.MoveRefused as exc:
                    stopped = f"stopped before Z {z:g}: {exc}"
                    break
                sleep(settle_s)
                light.verify()  # read the light object again: a command alone proves nothing
                settled = bed_view.read_motion(adapter).z
                before = guard.sample()
                jpeg, frozen = B._fresh_frame(device, camera, sleep, cfg)
                conditions = guard.finish(before, jpeg)
                light.verify()
                shots.append(
                    {
                        "z": z,
                        "settled": settled,
                        "jpeg": jpeg,
                        "frozen": frozen,
                        "light": dict(light.report.to_dict()),
                        "conditions": conditions,
                    }
                )
        restore_error = trip.restore_error
    view = {
        "moved_from": m.z,
        "restored": restore_error is None,
        "restore_error": restore_error,
        "stopped": stopped,
    }
    return shots, light.report.to_dict(), view


def _stage(
    device: Device,
    cfg: BedConfig,
    d: Path,
    shots: Sequence[dict[str, Any]],
    heights: Sequence[float],
    plate: bool,
    batch: str,
    now: float,
    confirm_empty: str,
) -> tuple[list[B.Staged | None], list[dict[str, Any]]]:
    """Check every height: (the staged reference or None, the per-height report)."""
    staged: list[B.Staged | None] = []
    report: list[dict[str, Any]] = []
    by_z = {s["z"]: s for s in shots}
    for z in heights:
        shot = by_z.get(z)
        why = _shot_problem(shot)
        st: B.Staged | None = None
        if not why and shot is not None:
            try:
                st = _prepare(device, cfg, d, shot, plate, batch, now, confirm_empty)
            except UsageError as exc:
                why = [exc.message]
            else:
                why = _record_problem(st)
        row: dict[str, Any] = {
            "z_requested": z,
            "z_settled": None if shot is None else shot["settled"],
            "ok": not why,
            "reasons": why,
        }
        if st is not None and not why:
            row["id"] = st.extras["id"]
        staged.append(None if why else st)
        report.append(row)
    return staged, report


def _shot_problem(shot: dict[str, Any] | None) -> list[str]:
    if shot is None:
        return ["the bed never got there (the trip stopped earlier)"]
    out: list[str] = []
    if (
        shot["settled"] is None
        or abs(float(shot["settled"]) - float(shot["z"])) > SETTLE_TOL_MM
    ):
        out.append(
            f"the printer reports Z {shot['settled']} after the settle, not {shot['z']:g}"
        )
    if shot["frozen"]:
        out.append("the camera looks frozen (the same frame twice)")
    return out


def _prepare(
    device: Device,
    cfg: BedConfig,
    d: Path,
    shot: dict[str, Any],
    plate: bool,
    batch: str,
    now: float,
    confirm_empty: str,
) -> B.Staged:
    return B.prepare_reference(
        device,
        cfg,
        d,
        plate=plate,
        z=float(shot["settled"]),
        jpeg=shot["jpeg"],
        frame_z=float(shot["z"]),
        now=now,
        from_file=False,
        z_source="printer-read",
        light_check=lambda: shot["light"],
        provenance=bed_refs.provenance("owner-assumed", "heights", why=confirm_empty),
        capture_conditions=shot["conditions"],
        batch=batch,
    )


def _record_problem(st: B.Staged) -> list[str]:
    """Why a prepared reference may not be published: the picture does not validate, or the light was not READ on."""
    from printer_ops.reference_conditions import record_problems

    out = record_problems(st.extras)
    val = st.extras["validation"]
    if not val["ok"]:
        out += [str(r) for r in val["reasons"]] or ["the picture failed validation"]
    if not bed_refs.light_verified(st.extras["light_check"]):
        out.append(
            "the light was not read as on after the settle (or the picture is not lit): the reference is not lit"
        )
    return out


def _clashes(staged: Sequence[B.Staged | None]) -> list[str]:
    """Two heights of one batch that would replace each other (the camera sees the plate alike at both)."""
    live = [s for s in staged if s is not None]
    return [
        f"Z {a.z:g} and Z {b.z:g} look the same to the camera: one reference stands for both"
        for i, a in enumerate(live)
        for b in live[i + 1 :]
        if a.match(a.z, b.z)
    ]


def _publish(
    d: Path, staged: Sequence[B.Staged], batch: str, now: float, printer: str
) -> list[str]:
    """Write the whole set or none of it. -> the published reference ids."""
    stage = d / f".stage-{batch}"
    stage.mkdir(parents=True)
    replaced: list[Path] = []
    moved: list[Path] = []
    try:
        for st in staged:
            B.store_staged(stage, st)
        for st in staged:
            replaced += B._drop_replaced(d, st.kind, st.z, st.match, st.tags, now)
        for f in sorted(
            stage.iterdir(), key=lambda p: p.suffix == ".json"
        ):  # the .json last: the store keys on it
            os.replace(f, d / f.name)
            moved.append(d / f.name)
        bed_refs.record_batch(
            printer, batch, [str(st.extras["id"]) for st in staged], now, d
        )
    except BaseException:
        for f in moved:
            f.unlink(missing_ok=True)
        for f in replaced:
            if f.exists():
                os.replace(f, d / f.name)
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return [str(st.extras["id"]) for st in staged]


def _refusal(
    view: dict[str, Any], clashes: Sequence[str], report: Sequence[dict[str, Any]]
) -> str | None:
    """Why nothing may be published (None when the whole set may be)."""
    if not view["restored"]:
        return "bed restoration failed; no reference batch published"
    if view["stopped"]:
        return str(view["stopped"])
    if clashes:
        return "; ".join(clashes)
    if not all(r["ok"] for r in report):
        bad = ", ".join(f"Z {r['z_requested']:g}" for r in report if not r["ok"])
        return f"{bad} did not pass: nothing was published"
    return None


def capture_heights(
    device: Device,
    cfg: BedConfig,
    heights: Sequence[float],
    *,
    plate: bool = True,
    part_height: float | None = None,
    adapter: Any = None,
    camera: Any = None,
    now: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    settle_s: float | None = None,
    confirm_empty: str | None = None,
) -> dict[str, Any]:
    """Capture one reference per toolhead Z in `heights` in one trip; all or nothing. -> {batch, published, heights
    [{z_requested, z_settled, ok, reasons, id}], refused, light, view, paths}. The bed ends where it was found."""
    from printer_ops import make_adapter

    if not str(confirm_empty or '').strip():
        raise UsageError('reference capture needs explicit --confirm-empty WHY', command='printer bed')
    from printer_ops.reference_conditions import CaptureGuard

    now = time.time() if now is None else now
    zs = list(heights)
    _refuse_hidden(device, cfg, zs)
    adapter = adapter if adapter is not None else make_adapter(device, timeout=10.0)
    guard = CaptureGuard(adapter, cfg.reference_park_xy)
    guard.sample()
    camera = camera if camera is not None else B.camera_for(device, cfg)
    batch = "b" + hashlib.sha256(f"{device.name}:{now}:{zs}".encode()).hexdigest()[:10]
    shots, light, view = _trip(
        device,
        cfg,
        zs,
        adapter,
        camera,
        part_height,
        sleep,
        AUTO_VIEW_SETTLE_S if settle_s is None else settle_s,
        guard,
    )
    d = B.refs_dir(device.name)
    d.mkdir(parents=True, exist_ok=True)
    staged, report = _stage(device, cfg, d, shots, zs, plate, batch, now, str(confirm_empty))
    clashes = _clashes(staged)
    refused = _refusal(view, clashes, report)
    ids: list[str] = []
    if refused is None:
        with B._flock(d / ".capture.lock"):
            ids = _publish(
                d, [s for s in staged if s is not None], batch, now, device.name
            )
    return {
        "batch": batch if ids else None,
        "published": bool(ids),
        "ids": ids,
        "heights": report,
        "refused": refused,
        "light": light,
        "view": view,
    }


def text(device: Device, res: dict[str, Any]) -> str:
    lines = []
    if res["published"]:
        lines.append(
            f"{device.name}: {len(res['ids'])} reference(s) published together (batch {res['batch']}):"
        )
    else:
        lines.append(f"{device.name}: NOTHING published: {res['refused']}")
    for r in res["heights"]:
        mark = "ok" if r["ok"] else "FAILED: " + "; ".join(r["reasons"])
        lines.append(
            f"  Z {r['z_requested']:g} (settled {r['z_settled']}): {mark}"
            + (f"  id {r['id']}" if r.get("id") else "")
        )
    view = res["view"]
    lines.append(
        "  bed put back"
        if view["restored"]
        else f"  BED NOT PUT BACK: {view['restore_error']}"
    )
    if res["light"].get("text"):
        lines.append(f"  light: {res['light']['text']}")
    lines.append(
        "  provenance: explicit empty-plate confirmation; light and parked-head telemetry stored per frame"
    )
    return "\n".join(lines)


__all__ = ["MAX_HEIGHTS", "capture_heights", "parse_heights", "text"]
