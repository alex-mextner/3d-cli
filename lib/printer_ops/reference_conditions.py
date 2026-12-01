"""Reference capture admission: explicit emptiness, verified light and a stationary parked head.

Reads printer telemetry only. The parking XY must be configured AFTER a human checks its
camera view; there is deliberately no inferred/default park and no XY motion here. A missing
proof prevents replacing a reference. The image and the operator's statement are complementary:
no image heuristic proves that a plate is physically empty.
"""
from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from collections.abc import Callable

from errors import UsageError

QUIET = frozenset({'idle', 'standby', 'complete', 'cancelled'})
PARK_TOL_MM = 0.5
STILL_TOL_MM = 0.05
MAX_CAPTURE_S = 30.0
MIN_VIEW = 0.85
MOTION_SETTLE_S = 0.5
MAX_STILL_SPEED_MM_S = 0.01


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _vector(value: object, length: int) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) < length:
        return None
    numbers = value[:length]
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in numbers):
        return None
    return [float(x) for x in numbers]


def parse_park(value: object) -> tuple[float, float] | None:
    if value is None:
        return None
    xy = _vector(value, 2)
    if xy is None or not isinstance(value, (list, tuple)) or len(value) != 2:
        raise UsageError('reference_park_xy needs two finite coordinates [X, Y]', command='printer bed')
    return xy[0], xy[1]


def _motion_problem(s: Mapping[str, Any], xyz: Sequence[float]) -> str | None:
    """Firmware estimates, not encoders: commanded endpoints alone do not establish rest.

    Klipper idle_timeout Ready follows the lookahead/queue barrier. Also require the
    MCU estimate past the last scheduled move and motion_report at rest at that endpoint.
    Missing telemetry fails closed. No M400 or other G-code is sent by this gate.
    """
    times = _vector([s.get('print_time'), s.get('estimated_print_time')], 2)
    if s.get('idle_state') not in ('Ready', 'Idle') or times is None:
        return 'motion queue idle state is unverified or busy'
    if times[1] - times[0] < MOTION_SETTLE_S:
        return 'motion queue has not finished and settled'
    live = _vector(s.get('live_position'), 3)
    speeds = _vector([s.get('live_velocity'), s.get('live_extruder_velocity')], 2)
    if live is None or speeds is None:
        return 'live motion telemetry is missing: stationary head is unverified'
    if any(abs(v) > MAX_STILL_SPEED_MM_S for v in speeds):
        return 'head or extruder is still moving'
    if any(abs(a - b) > STILL_TOL_MM for a, b in zip(live, xyz, strict=True)):
        return 'live head position has not reached the commanded parking endpoint'
    return None


def _snapshot_problem(s: Mapping[str, Any], park: Sequence[float]) -> str | None:
    if s.get('state') not in QUIET or s.get('is_active') is not False or s.get('is_paused') is not False:
        return f"printer is {s.get('state')!r}, busy or its idle state is unverified"
    if not set('xyz') <= set(str(s.get('homed_axes', ''))):
        return 'axes are not homed: the head parking position is unverified'
    xyz = _vector(s.get('position'), 3)
    if xyz is None or any(abs(xyz[i] - park[i]) > PARK_TOL_MM for i in range(2)):
        return 'head is not at the verified reference parking XY'
    return _motion_problem(s, xyz)


def proof_problem(proof: object, *, z: float | None = None) -> str | None:
    p = _mapping(proof)
    park = _vector(p.get('park_xy'), 2)
    if p.get('schema') != 1 or park is None:
        return 'capture conditions missing: no verified parked-head telemetry'
    before, after = _mapping(p.get('before')), _mapping(p.get('after'))
    for s in (before, after):
        why = _snapshot_problem(s, park)
        if why:
            return why
    a, b = _vector(before.get('position'), 3), _vector(after.get('position'), 3)
    assert a is not None and b is not None
    if any(abs(x - y) > STILL_TOL_MM for x, y in zip(a, b, strict=True)):
        return 'head or bed moved while the reference frame was captured'
    if before.get('print_time') != after.get('print_time'):
        return 'new motion was scheduled during reference exposure'
    stamps = _vector([before.get('ts'), after.get('ts')], 2)
    if stamps is None or not 0 <= stamps[1] - stamps[0] <= MAX_CAPTURE_S:
        return 'reference capture telemetry is stale or unordered'
    if z is not None and abs(b[2] - z) > STILL_TOL_MM:
        return 'captured frame Z differs from the parked-head telemetry'
    return None


def _empty_problems(meta: Mapping[str, Any]) -> list[str]:
    prov = _mapping(meta.get('provenance'))
    basis = prov.get('empty_basis')
    if basis in ('operator-capture', 'owner-assumed'):
        return [] if str(prov.get('why') or '').strip() else [
            'empty plate needs an explicit current confirmation; capture alone is not confirmation']
    if basis == 'verified-clear':
        e = _mapping(prov.get('evidence'))
        return [] if e.get('bed') == 'clear' and e.get('plate') == 'present' else [
            'empty-plate provenance lacks a clear plate-present verdict']
    return ['empty-plate provenance is missing']


def _image_problems(meta: Mapping[str, Any]) -> list[str]:
    problems = []
    light = _mapping(meta.get('light_check'))
    if light.get('verified_on') is not True or light.get('image_lit') is not True:
        problems.append('light must be read back ON and the actual frame must be lit')
    val = _mapping(meta.get('validation'))
    metrics = _mapping(val.get('metrics'))
    view = metrics.get('plate_view')
    if isinstance(view, bool) or not isinstance(view, (int, float)) or not MIN_VIEW <= view <= 1:
        problems.append('at least 85% of the plate must be visible in a validated view')
    if val.get('ok') is not True:
        problems.append('reference picture validation failed')
    if metrics.get('occlusion_checked') is not True:
        problems.append('reference picture has no head-occlusion check')
    return problems


def _pose_problems(meta: Mapping[str, Any]) -> list[str]:
    problems = []
    settled = _mapping(meta.get('z_detail')).get('settled')
    z = float(settled) if isinstance(settled, (int, float)) and not isinstance(settled, bool) else None
    if z is None or not math.isfinite(z):
        problems.append('settled capture Z is unverified')
    if _mapping(meta.get('capture_conditions')).get('frame_sha256') != _mapping(meta.get('image')).get('sha256'):
        problems.append('parked-head evidence is not bound to this exact picture')
    why = proof_problem(meta.get('capture_conditions'), z=z)
    if why:
        problems.append(why)
    return problems


def record_problems(meta: Mapping[str, Any]) -> list[str]:
    """One admission rule for the bank and every publisher, including refresh and import."""
    return _empty_problems(meta) + _image_problems(meta) + _pose_problems(meta)


class CaptureGuard:
    """Read before AND after camera acquisition; never move, home, heat, pause or resume."""
    def __init__(self, adapter: Any, park_xy: tuple[float, float] | None) -> None:
        self.adapter, self.park_xy = adapter, park_xy

    def sample(self) -> dict[str, Any]:
        if self.park_xy is None:
            raise UsageError(
                'reference parking is not configured: set watch.bed.reference_park_xy only after checking '
                'a photo with the head away from the visible plate; nothing was moved', command='printer bed')
        status = _mapping(self.adapter.query(
            'toolhead&motion_report&idle_timeout&print_stats&virtual_sdcard&pause_resume'))
        head = _mapping(status.get('toolhead'))
        motion = _mapping(status.get('motion_report'))
        s = {
            'ts': time.time(), 'position': head.get('position'), 'homed_axes': head.get('homed_axes'),
            'state': _mapping(status.get('print_stats')).get('state'),
            'is_active': _mapping(status.get('virtual_sdcard')).get('is_active'),
            'is_paused': _mapping(status.get('pause_resume')).get('is_paused'),
            'idle_state': _mapping(status.get('idle_timeout')).get('state'),
            'print_time': head.get('print_time'),
            'estimated_print_time': head.get('estimated_print_time'),
            'live_position': motion.get('live_position'),
            'live_velocity': motion.get('live_velocity'),
            'live_extruder_velocity': motion.get('live_extruder_velocity'),
        }
        why = _snapshot_problem(s, self.park_xy)
        if why:
            raise UsageError(f'{why}; no reference accepted and no head movement requested', command='printer bed')
        return s

    def finish(self, before: dict[str, Any], jpeg: bytes) -> dict[str, Any]:
        proof = {'schema': 1, 'park_xy': list(self.park_xy or ()), 'before': before, 'after': self.sample(),
                 'frame_sha256': hashlib.sha256(jpeg).hexdigest()}
        why = proof_problem(proof)
        if why:
            raise UsageError(why, command='printer bed')
        return proof


def observed_frame(guard: CaptureGuard, take: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Observation still works without a parked head; such a frame cannot become a reference."""
    try:
        before = guard.sample()
    except Exception as exc:
        return {**take(), 'capture_conditions_error': str(exc)}
    result = take()
    if not result.get('raw_frame'):
        return result
    try:
        proof = guard.finish(before, Path(str(result['raw_frame'])).read_bytes())
    except Exception as exc:
        return {**result, 'capture_conditions_error': str(exc)}
    return {**result, 'capture_conditions': proof}
