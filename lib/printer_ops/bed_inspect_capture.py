"""Read-only exposure telemetry and classification for the explicit bed inspector."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from printer_ops.bed_inspection import Observation
from printer_ops.reference_conditions import proof_problem

QUERY = "toolhead&motion_report&idle_timeout&print_stats&virtual_sdcard&pause_resume&webhooks"


def snapshot(adapter: Any, clock: Callable[[], float]) -> dict[str, Any]:
    st = adapter.query(QUERY)
    head, motion, stats = (
        st.get(k) or {} for k in ("toolhead", "motion_report", "print_stats")
    )
    return {
        "ts": clock(),
        "position": head.get("position"),
        "homed_axes": head.get("homed_axes"),
        "state": stats.get("state"),
        "filename": stats.get("filename"),
        "ready": (st.get("webhooks") or {}).get("state") == "ready",
        "is_active": (st.get("virtual_sdcard") or {}).get("is_active"),
        "file_position": (st.get("virtual_sdcard") or {}).get("file_position"),
        "is_paused": (st.get("pause_resume") or {}).get("is_paused"),
        "idle_state": (st.get("idle_timeout") or {}).get("state"),
        "print_time": head.get("print_time"),
        "estimated_print_time": head.get("estimated_print_time"),
        "live_position": motion.get("live_position"),
        "live_velocity": motion.get("live_velocity"),
        "live_extruder_velocity": motion.get("live_extruder_velocity"),
    }


def trusted_z(telemetry: dict[str, Any]) -> float | None:
    pos = telemetry.get("position")
    if not set("xyz") <= set(str(telemetry.get("homed_axes") or "")):
        return None
    if not isinstance(pos, (list, tuple)) or len(pos) < 3:
        return None
    z = pos[2]
    return (
        float(z)
        if isinstance(z, (float, int)) and not isinstance(z, bool) and math.isfinite(z)
        else None
    )


def exposure_problem(
    before: dict[str, Any], after: dict[str, Any], park: Any
) -> str | None:
    if before.get("ready") is not True or after.get("ready") is not True:
        return "printer readiness is unverified"
    if any(
        before.get(key) != after.get(key)
        for key in ("state", "filename", "file_position")
    ):
        return "job state/progress changed during exposure"
    return proof_problem(
        {"schema": 1, "park_xy": park, "before": before, "after": after},
        z=trusted_z(after),
    )


def classify_frame(
    device: Any, cfg: Any, jpeg: bytes, z: float, now: float
) -> dict[str, Any]:
    import bed_refcheck
    import bed_refs
    import bed_state

    image = bed_state.decode_small(jpeg)
    match = bed_state.z_match(device, cfg)
    view = match.picker_view(z)
    _, surface, _ = bed_state.build_masks(device, cfg, z, image.shape[:2])
    quality = bed_refcheck.frame_validity(image, surface, view)
    ctx = bed_refs.JudgeContext("on", cfg.plate, cfg.reference_max_age_days, now)
    verdict = bed_state.classify(
        image,
        bed_state.RefStore(device.name).load(),
        z,
        device.name,
        bed_state.thresholds_for(cfg),
        match,
        ctx,
    )
    ref = verdict.info.get("reference") or {}
    return {
        "bed": verdict.bed,
        "plate": verdict.plate,
        "reason": verdict.reason,
        "reference_valid": ref.get("status") == "valid"
        and not verdict.info.get("reference_light_mismatch"),
        "view_fraction": view,
        "reference": ref,
        "metrics": verdict.metrics,
        "quality_problems": quality.reasons,
        "quality_metrics": quality.metrics,
    }


def take_frame(
    device: Any,
    cfg: Any,
    *,
    adapter: Any,
    camera: Any,
    light: Any,
    out: Path,
    index: int,
    view_key: str,
    clock: Callable[[], float],
    judge: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    before = snapshot(adapter, clock)
    light_before = light.checked_report()
    camera.keepalive()
    frame = camera.grab()
    after = snapshot(adapter, clock)
    light_after = light.checked_report()
    jpeg = bytes(frame.jpeg)
    digest = hashlib.sha256(jpeg).hexdigest()
    path = out / f"frame-{index:03d}.jpg"
    with path.open("xb") as fh:
        fh.write(jpeg)
    z, now = trusted_z(after), clock()
    problem = exposure_problem(before, after, cfg.reference_park_xy)
    problems = [problem] if problem else []
    lit = (
        light_before.get("verified_on") is True
        and light_after.get("verified_on") is True
    )
    result: dict[str, Any] = {
        "bed": "unknown",
        "plate": "unknown",
        "reason": problem or "light unverified",
    }
    if not problem and lit and z is not None:
        try:
            result = judge(device, cfg, jpeg, z, now)
            problems.extend(result.get("quality_problems", []))
        except (
            Exception
        ) as exc:  # evidence is retained even if the image cannot be decoded/classified
            problems.append(f"classification unavailable: {type(exc).__name__}: {exc}")
    modified = getattr(frame, "modified", None)
    if isinstance(modified, (float, int)) and modified < before["ts"] - 1.0:
        problems.append("frame predates settled exposure telemetry")
    row = Observation(
        digest,
        now,
        modified,
        view_key,
        z,
        str(result["bed"]),
        str(result["plate"]),
        lit,
        result.get("reference_valid") is True,
        result.get("view_fraction"),
        tuple(problems),
    )
    return {
        "observation": asdict(row),
        "path": str(path),
        "telemetry": {"before": before, "after": after},
        "light": {"before": light_before, "after": light_after},
        "judgement": result,
    }
