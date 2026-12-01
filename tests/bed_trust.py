"""Synthetic bank-reader fixtures (issue #789); NOT tests of reference admission.

A verdict (clear bed, plate present / missing) stands only on a `valid` reference taken in a KNOWN light: a validated
picture and honest empty-bed provenance (`bed_refs.provenance`). Tests whose subject is the bed verdict (not the
trust rules, which tests/test_bed_refs_ledger.py and tests/test_bed_reference_cli.py cover) store their references
through `capture_trusted`: the operator vouches for the empty bed and the light was on.
"""

from __future__ import annotations

from typing import Any

import bed_refs
import bed_state as B

TRUST = bed_refs.provenance("operator-capture", "synthetic reader fixture", why="TEST: declared empty")


def capture_trusted(device: Any, cfg: Any, **kw: Any) -> dict[str, Any]:
    """Seed a bank-reader fixture, NOT public capture. These historical low-view photographs exercise
    registration/classification at different Z; their synthetic trust metadata is an input to those tests.
    Actual capture admission (including rejection of these low views) has dedicated CLI/pixel tests.
    """
    import time
    from errors import UsageError
    from reference_conditions_fixtures import proof

    frame = kw.get("frame")
    z = kw.get("frame_z")
    if frame is None:
        state, z = kw.get("printer_fn", B.read_printer)(device)
        if state not in B.QUIET_STATES:
            raise UsageError(f"{device.name} is {state}: fixture needs an idle printer", command="printer bed")
        before = kw.get("before_frame")
        if before:
            before()
        frame = B.grab(kw["camera"])
    z, frame = B._reference_frame(device, None, B.read_printer, frame, z, cfg=cfg)
    d = B.refs_dir(device.name)
    d.mkdir(parents=True, exist_ok=True)
    now = kw.get("now", time.time())
    light = kw.get("light_state", lambda: "on")()
    report = kw.get("light_check")
    if report is None:
        def report() -> dict[str, Any]:
            return {"found": True, "on_for_frame": light == "on", "verified_on": light == "on"}
    st = B.prepare_reference(device, cfg, d, plate=kw.get("plate", True), z=z, jpeg=frame,
                             frame_z=z, now=now, from_file=False, z_source="synthetic-fixture",
                             light_check=report, provenance=kw.get("provenance", TRUST),
                             assumed=kw.get("assumed"), capture_conditions=proof(frame, z, now))
    # Fixture-only trust is declared; production validators are NOT patched or disabled.
    st.extras['validation'] = bed_refs.validation_record(
        True, [], {"plate_view": 0.98, "occlusion_checked": True, "luma_p50": 120.0}, now)
    tags = bed_refs.Tags(light, cfg.plate, kw.get("assumed"))
    return B._store_reference(d, st.kind, st.z, st.jpeg, st.img, st.volume, st.surface,
                              st.source, st.match, st.now, tags, st.extras)


def trusted_reference(*args: Any, **kw: Any) -> B.Reference:
    """A `B.Reference` built by hand for a classifier test: a valid one taken in a known light (`on` unless the test
    names another), like what a trustworthy capture stores and `RefStore` loads."""
    from dataclasses import replace

    ref = B.Reference(*args, **kw)
    return replace(ref, status=bed_refs.VALID, light=ref.light if ref.light != bed_refs.LIGHT_UNKNOWN else "on")
