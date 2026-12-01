"""Synthetic capture metadata for tests that seed banks, not fake physical evidence.

Bank-reader tests deliberately install malformed/historical records directly. Public capture
admission is exercised separately in test_reference_capture_conditions and CLI workflows.
"""
from __future__ import annotations
import hashlib
from typing import Any


def proof(jpeg: bytes, z: float, now: float = 1000) -> dict[str, Any]:
    state = {'state': 'complete', 'is_active': False, 'is_paused': False, 'homed_axes': 'xyz',
             'position': [20.0, 300.0, z], 'ts': now,
             'idle_state': 'Ready', 'print_time': 100.0, 'estimated_print_time': 101.0,
             'live_position': [20.0, 300.0, z], 'live_velocity': 0.0, 'live_extruder_velocity': 0.0}
    return {'schema': 1, 'park_xy': [20.0, 300.0], 'before': state,
            'after': {**state, 'ts': now + 0.1}, 'frame_sha256': hashlib.sha256(jpeg).hexdigest()}


def seed_reference(device: Any, cfg: Any, jpeg: bytes, z: float, now: float, *,
                   light_check: Any, provenance: Any, **kwargs: Any) -> dict[str, Any]:
    """Install a declared test fixture including invalid ones, without using public capture."""
    import bed_state as B
    from dataclasses import replace
    if B.camera_model(device, cfg) is None:
        cfg = replace(cfg, views=((z, 1.0),))  # test ROI is the declared whole plate
    d = B.refs_dir(device.name)
    d.mkdir(parents=True, exist_ok=True)
    st = B.prepare_reference(device, cfg, d, plate=True, z=z, jpeg=jpeg, frame_z=z,
                             now=now, from_file=False, z_source='fixture-telemetry',
                             light_check=light_check, provenance=provenance,
                             capture_conditions=proof(jpeg, z, now), **kwargs)
    return B._store_reference(d, st.kind, st.z, st.jpeg, st.img, st.volume, st.surface,
                              st.source, st.match, st.now, st.tags, st.extras)
