"""Owner's reference prerequisites, all offline: no test contacts a physical printer."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

np = pytest.importorskip('numpy')
pytest.importorskip('cv2')
import bed_refs as R  # noqa: E402
import bed_refcheck as C  # noqa: E402
import bed_state as B  # noqa: E402
from bed_ref_fixtures import bed_cfg, jpeg, plate_frame, u1_device  # noqa: E402
from errors import UsageError  # noqa: E402


def staged(tmp_path: Path) -> Any:
    device = u1_device()
    return B.prepare_reference(
        device, bed_cfg(device), tmp_path, plate=True, z=10,
        jpeg=jpeg(plate_frame(device, 10)), frame_z=10, now=1000,
        from_file=False, z_source='printer-read',
        light_check=lambda: {'verified_on': True, 'on_for_frame': True, 'found': True},
        provenance=R.provenance('operator-capture', 'capture'),
    )


def test_bare_capture_is_not_empty_plate_and_parked_head_evidence(tmp_path: Path) -> None:
    st = staged(tmp_path)
    with pytest.raises(UsageError, match='empty|park|conditions'):
        B.store_staged(tmp_path, st)
    assert not list(tmp_path.glob('plate*.jpg'))


def test_operator_capture_without_explicit_empty_confirmation_is_untrusted(tmp_path: Path) -> None:
    st = staged(tmp_path)
    meta = dict(st.extras, kind='plate', z=10, ts=1000, plate='default')
    live = B.live_identity(u1_device(), bed_cfg(u1_device()), st.jpeg, 1000)
    assert not R.job_usable(meta, R.assess(meta, R.Ledger('u1'), live))


def test_small_visible_corner_is_not_an_acceptable_reference() -> None:
    device = u1_device()
    image = plate_frame(device, 10)
    _, mask, _ = B.build_masks(device, bed_cfg(device), 10, image.shape[:2])
    assert not C.frame_validity(image, mask, 0.149).ok


def test_uniform_covered_camera_cannot_be_a_reference() -> None:
    image = np.full((270, 480, 3), 120, dtype=np.uint8)
    assert not C.frame_validity(image, np.ones((270, 480), dtype=bool), 0.98).ok


class Telemetry:
    """Read-only fake at an explicitly configured test-only parking point."""
    def __init__(self) -> None:
        self.position = [20.0, 300.0, 10.0, 0.0]
        self.state = 'complete'
        self.active = False
        self.paused = False
        self.homed = 'xyz'
        self.calls: list[str] = []

    def query(self, objects: str) -> dict[str, Any]:
        return self._get('/printer/objects/query?' + objects)['status']

    def _get(self, path: str) -> dict[str, Any]:
        self.calls.append(path)
        return {'status': {
            'toolhead': {'position': self.position[:], 'homed_axes': self.homed,
                         'print_time': 100.0, 'estimated_print_time': 101.0},
            'idle_timeout': {'state': 'Ready'},
            'motion_report': {'live_position': self.position[:], 'live_velocity': 0.0,
                              'live_extruder_velocity': 0.0},
            'print_stats': {'state': self.state},
            'virtual_sdcard': {'is_active': self.active},
            'pause_resume': {'is_paused': self.paused},
        }}


def trusted_staged(tmp_path: Path) -> Any:
    from printer_ops.reference_conditions import CaptureGuard
    st = staged(tmp_path)
    adapter = Telemetry()
    guard = CaptureGuard(adapter, (20.0, 300.0))
    st.extras['provenance'] = R.provenance('owner-assumed', 'capture', why='TEST: plate inspected clear')
    st.extras['capture_conditions'] = guard.finish(guard.sample(), st.jpeg)
    return st


def test_a_lit_visible_empty_parked_reference_is_published_and_usable(tmp_path: Path) -> None:
    st = trusted_staged(tmp_path)
    record = B.store_staged(tmp_path, st)
    meta = __import__('json').loads(Path(record['path']).with_suffix('.json').read_text())
    live = B.live_identity(u1_device(), bed_cfg(u1_device()), st.jpeg, 1000)
    assert R.job_usable(meta, R.assess(meta, R.Ledger('u1'), live))
    assert Path(record['path']).read_bytes() == st.jpeg


@pytest.mark.parametrize('field,value', [
    ('state', 'printing'), ('state', 'paused'), ('state', 'error'),
    ('active', True), ('paused', True), ('homed', ''),
    ('position', [100.0, 100.0, 10.0, 0.0]),
    ('position', [float('nan'), 300.0, 10.0]),
])
def test_bad_printer_state_cannot_produce_parked_head_proof(field: str, value: Any) -> None:
    from printer_ops.reference_conditions import CaptureGuard
    adapter = Telemetry()
    setattr(adapter, field, value)
    with pytest.raises(UsageError):
        CaptureGuard(adapter, (20.0, 300.0)).sample()
    assert all(p.startswith('/printer/objects/query?') for p in adapter.calls)


def test_unconfigured_park_does_not_even_contact_the_printer() -> None:
    from printer_ops.reference_conditions import CaptureGuard
    adapter = Telemetry()
    with pytest.raises(UsageError, match='not configured'):
        CaptureGuard(adapter, None).sample()
    assert not adapter.calls


def test_motion_during_exposure_refuses_the_picture() -> None:
    from printer_ops.reference_conditions import CaptureGuard
    adapter = Telemetry()
    guard = CaptureGuard(adapter, (20.0, 300.0))
    before = guard.sample()
    adapter.position[2] += 1
    with pytest.raises(UsageError, match='moved'):
        guard.finish(before, b'picture')


@pytest.mark.parametrize('damage', ['no_light', 'other_frame', 'no_empty_reason', 'wrong_z', 'missing_park'])
def test_bad_record_never_replaces_an_existing_reference(tmp_path: Path, damage: str) -> None:
    st = trusted_staged(tmp_path)
    if damage == 'no_light':
        st.extras['light_check']['verified_on'] = False
    elif damage == 'other_frame':
        st.extras['capture_conditions']['frame_sha256'] = 'wrong'
    elif damage == 'no_empty_reason':
        st.extras['provenance'].pop('why')
    elif damage == 'wrong_z':
        st.extras['z_detail']['settled'] = 30
    else:
        st.extras.pop('capture_conditions')
    prior = tmp_path / 'plate-z10.0.jpg'
    prior.write_bytes(b'old proof must survive')
    with pytest.raises(UsageError):
        B.store_staged(tmp_path, st)
    assert prior.read_bytes() == b'old proof must survive'


def test_multi_height_capture_needs_empty_confirmation_before_any_action(tmp_path: Path) -> None:
    import bed_reference_heights as H
    adapter = Telemetry()
    device = u1_device()
    with pytest.raises(UsageError, match='confirm-empty'):
        H.capture_heights(device, bed_cfg(device), [10], adapter=adapter)
    assert not adapter.calls


def test_cli_capture_requires_confirmation_before_real_adapters(monkeypatch: Any) -> None:
    import argparse
    import bed_reference_cli as CLI
    args = argparse.Namespace(capture=True, confirm_empty=None, heights=None, show=False, check=False,
                              z=None, sheet=None, reset=False, id=None)
    with pytest.raises(UsageError, match='requires --confirm-empty'):
        CLI.validate(args)


def test_multi_height_reference_keeps_light_and_park_proof_for_each_picture(tmp_path: Path, monkeypatch: Any) -> None:
    from dataclasses import replace
    import bed_reference_heights as H
    from test_bed_light import LightPrinter
    from test_bed_view import CFG, device

    class ParkedPrinter(LightPrinter):
        def query(self, objects: str) -> dict[str, Any]:
            s = super().query(objects)
            s['virtual_sdcard'] = {'is_active': False}
            s['pause_resume'] = {'is_paused': False}
            s['toolhead']['position'][:2] = [20.0, 300.0]
            s['motion_report']['live_position'][:2] = [20.0, 300.0]
            return s

    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'data'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    printer = ParkedPrinter('complete', 200.0)
    cfg = replace(CFG, reference_park_xy=(20.0, 300.0))
    result = H.capture_heights(device(), cfg, [30, 70], adapter=printer, camera=printer.camera(),
        confirm_empty='TEST: operator cleared and inspected the plate', part_height=0,
        sleep=lambda _: None, settle_s=0)
    assert result['published'], result
    assert result['view']['restored'] and printer.z == 200
    assert printer.lit is False
    files = list(B.refs_dir('u1').glob('plate*.json'))
    assert len(files) == 2
    import json
    from printer_ops.reference_conditions import record_problems
    for path in files:
        meta = json.loads(path.read_text())
        assert not record_problems(meta)
        assert meta['light_check']['verified_on'] is True
        assert meta['capture_conditions']['before']['position'][:2] == [20.0, 300.0]
    assert not any(' X' in line or ' Y' in line for line in printer.scripts)


def test_single_capture_uses_fresh_frames_and_the_same_parked_position(tmp_path: Path, monkeypatch: Any) -> None:
    from dataclasses import replace
    from types import SimpleNamespace
    from printer_ops.reference_conditions import CaptureGuard
    device = u1_device()
    data = jpeg(plate_frame(device, 10))

    class Camera:
        count = 0
        def keepalive(self) -> bool:
            return False
        def grab(self) -> Any:
            self.count += 1
            return SimpleNamespace(jpeg=data + str(self.count).encode())

    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'data'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    guard = CaptureGuard(Telemetry(), (20.0, 300.0))
    result = B.capture_reference(device, replace(bed_cfg(device), reference_park_xy=(20.,300.)),
        plate=True, camera=Camera(), printer_fn=lambda _: ('complete',10),
        assumed='TEST: clear empty plate', capture_guard=guard,
        light_check=lambda: {'verified_on':True,'on_for_frame':True,'found':True})
    assert Path(result['path']).is_file()
    assert result['capture_conditions']['before']['position'][2] == 10


def test_direct_capture_refuses_visible_objects_even_with_an_empty_confirmation(tmp_path: Path, monkeypatch: Any) -> None:
    from bed_ref_fixtures import block, paste
    from reference_conditions_fixtures import proof, seed_reference
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'data'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    dev = u1_device()
    cfg = bed_cfg(dev)
    base = plate_frame(dev, 10)
    light = lambda: {'verified_on': True, 'on_for_frame': True, 'found': True}  # noqa: E731
    seed_reference(dev, cfg, jpeg(base), 10, 1000, light_check=light,
                   provenance=R.provenance('owner-assumed', 'test', why='TEST: cleared plate'))
    occupied = jpeg(paste(base, block(dev, 10), (20, 220, 50)))
    with pytest.raises(UsageError, match='objects|occupied'):
        B.prepare_reference(dev, cfg, B.refs_dir(dev.name), plate=True, z=10, jpeg=occupied,
            frame_z=10, now=1001, from_file=False, z_source='printer-read', light_check=light,
            provenance=R.provenance('owner-assumed', 'test', why='TEST: this claim contradicts image'),
            capture_conditions=proof(occupied, 10, 1001))


@pytest.mark.parametrize("damage", ["pending", "moving", "live_position", "idle_busy", "missing", "new_motion"])
def test_commanded_parking_endpoint_does_not_prove_stationary_head(damage: str) -> None:
    from printer_ops.reference_conditions import CaptureGuard

    class PendingPrinter(Telemetry):
        def query(self, objects: str) -> dict[str, Any]:
            d = super().query(objects)
            if damage == "pending":
                d["toolhead"]["print_time"] = 103.0
            elif damage == "moving":
                d["motion_report"]["live_velocity"] = 5.0
            elif damage == "live_position":
                d["motion_report"]["live_position"] = [80., 150., 10., 0.]
            elif damage == "idle_busy":
                d["idle_timeout"]["state"] = "Printing"
            elif damage == "missing":
                d.pop("motion_report")
            elif len(self.calls) > 1:
                d["toolhead"]["print_time"] = 100.25  # moved out and back during exposure
            return d

    adapter = PendingPrinter()
    guard = CaptureGuard(adapter, (20., 300.))
    with pytest.raises(UsageError, match="motion|moving|stationary|position|queue"):
        guard.finish(guard.sample(), b"new reference frame")
    assert all(p.startswith('/printer/objects/query?') for p in adapter.calls)


def test_configured_view_reference_survives_recheck_without_camera_model(tmp_path: Path, monkeypatch: Any) -> None:
    from dataclasses import replace
    import bed_reference_cli as CLI
    import bed_refselect as S
    from reference_conditions_fixtures import proof

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    dev = replace(u1_device(), name="uncalibrated-test", model=None)
    cfg = replace(bed_cfg(dev), views=((10., .98),))
    data = jpeg(plate_frame(u1_device(), 10))
    assert B.camera_model(dev, cfg) is None
    staged_ref = B.prepare_reference(dev, cfg, B.refs_dir(dev.name), plate=True,
        z=10., jpeg=data, frame_z=10., now=1000., from_file=False, z_source="printer-read",
        light_check=lambda: {"verified_on": True, "on_for_frame": True, "found": True},
        provenance=R.provenance("owner-assumed", "capture", why="TEST: empty plate inspected"),
        capture_conditions=proof(data, 10., 1000.))
    B.refs_dir(dev.name).mkdir(parents=True, exist_ok=True)
    B.store_staged(B.refs_dir(dev.name), staged_ref)
    entries = S.inventory(dev, cfg, data, 1000.)
    assert isinstance(entries, list) and len(entries) == 1
    assert entries[0].why_not is None
    result = CLI.check_one(dev, cfg, entries[0], 0, None, 1001.)
    assert result["ok"], result
    again = S.inventory(dev, cfg, data, 1001.)
    assert isinstance(again, list) and again[0].why_not is None
