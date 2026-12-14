"""Test helper (issue #789): store a reference the way a trustworthy capture does.

A verdict (clear bed, plate present / missing) stands only on a `valid` reference taken in a KNOWN light: a validated
picture and honest empty-bed provenance (`bed_refs.provenance`). Tests whose subject is the bed verdict (not the
trust rules, which tests/test_bed_refs_ledger.py and tests/test_bed_reference_cli.py cover) store their references
through `capture_trusted`: the operator vouches for the empty bed and the light was on.
"""

from __future__ import annotations

from typing import Any

import bed_refs
import bed_state as B

TRUST = bed_refs.provenance("operator-capture", "test")


def capture_trusted(*args: Any, **kw: Any) -> dict[str, Any]:
    kw.setdefault("provenance", TRUST)
    if "light_state" not in kw and "light_check" not in kw:
        kw["light_state"] = lambda: "on"
    return B.capture_reference(*args, **kw)


def trusted_reference(*args: Any, **kw: Any) -> B.Reference:
    """A `B.Reference` built by hand for a classifier test: a valid one taken in a known light (`on` unless the test
    names another), like what a trustworthy capture stores and `RefStore` loads."""
    from dataclasses import replace

    ref = B.Reference(*args, **kw)
    return replace(ref, status=bed_refs.VALID, light=ref.light if ref.light != bed_refs.LIGHT_UNKNOWN else "on")
