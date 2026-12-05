"""model.py — verdicts, reasons, mate results and solver settings shared by the backends and the report (stdlib only).

WHAT: the four verdicts of a mate (`PASS`, `FAIL`, `UNVERIFIED`, `STALE`), the worst-first fold, `Reason` (a stable
  code + the sentence a human reads + whether it fails or only leaves the mate unverified), `Unsupported` (the
  exception a backend raises when the physics it was asked about is outside what it can compute), `MateResult` (what a
  backend reports for one mate) and `Settings` (the numerical settings recorded next to every result).
WHY: UNVERIFIED must never read as PASS. A mate is a PASS only when a backend ran to the end, said so
  (`evaluated`) and found no reason against it; a backend that cannot model a case says so with a code.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal

Verdict = Literal["PASS", "FAIL", "UNVERIFIED", "STALE"]
#: worst first: a failed requirement outranks stale evidence, which outranks an unmodelled one
VERDICT_ORDER: tuple[Verdict, ...] = ("FAIL", "STALE", "UNVERIFIED", "PASS")
SOLVER_VERSION = "3d.functional/1 solver 1.0.0"


@dataclass(frozen=True)
class Reason:
    code: str
    text: str
    verdict: Verdict = "FAIL"

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "verdict": self.verdict, "text": self.text}


def fail(code: str, text: str) -> Reason:
    return Reason(code, text, "FAIL")


def unverified(code: str, text: str) -> Reason:
    return Reason(code, text, "UNVERIFIED")


class Unsupported(Exception):
    """The case is outside what the backend models: the verdict is UNVERIFIED, with this code and sentence."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(f"{code}: {text}")
        self.code = code
        self.text = text


def worst(verdicts: list[Verdict]) -> Verdict:
    """Fold verdicts worst-first; no verdicts at all is not a PASS."""
    for v in VERDICT_ORDER:
        if v in verdicts:
            return v
    return "UNVERIFIED"


@dataclass(frozen=True)
class Settings:
    """Numerical settings of the 2D backend. The defaults are the converged ones (see docs/commands/functional.md)."""

    element_size_mm: float = (
        0.3  # interior lattice step; the boundary is sampled at half of it
    )
    step_mm: float = 0.02  # tube displacement per quasi-static step
    strain_abort_factor: float = (
        3.0  # a sweep stops once the strain passes this multiple of the allowable
    )
    travel_factor: float = (
        3.0  # how far (in tube diameters) the tube is moved to find the way out / in
    )
    curve_points: int = 120  # samples kept of every force-displacement curve

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


@dataclass
class MateResult:
    name: str
    part: str
    counterpart: str
    mount: str
    method: str = "NONE"  # REDUCED_ORDER_2D_FE_CONTACT | ANALYTICAL_SCREEN | NONE
    evaluated: bool = (
        False  # the backend ran to the end; without it the mate is never a PASS
    )
    stale: bool = False
    reasons: list[Reason] = field(default_factory=list)
    measured: dict[str, Any] = field(default_factory=dict)
    insertion: dict[str, Any] = field(default_factory=dict)
    extraction: list[dict[str, Any]] = field(default_factory=list)
    axial: list[dict[str, Any]] = field(default_factory=list)
    strain: dict[str, Any] = field(default_factory=dict)
    mesh: dict[str, Any] = field(default_factory=dict)
    assumptions: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    runtime_s: float = 0.0

    @property
    def verdict(self) -> Verdict:
        if any(r.verdict == "FAIL" for r in self.reasons):
            return "FAIL"
        if self.stale or any(r.verdict == "STALE" for r in self.reasons):
            return "STALE"
        if any(r.verdict == "UNVERIFIED" for r in self.reasons) or not self.evaluated:
            return "UNVERIFIED"
        return "PASS"

    def to_dict(self) -> dict[str, Any]:
        return json_safe(
            {
                "name": self.name,
                "part": self.part,
                "counterpart": self.counterpart,
                "mount": self.mount,
                "method": self.method,
                "verdict": self.verdict,
                "reasons": [r.to_dict() for r in self.reasons],
                "measured": self.measured,
                "insertion": self.insertion,
                "extraction": self.extraction,
                "axial": self.axial,
                "strain": self.strain,
                "mesh": self.mesh,
                "assumptions": self.assumptions,
                "limitations": self.limitations,
                "runtime_s": round(self.runtime_s, 3),
            }
        )


def json_safe(value: Any, digits: int = 6) -> Any:
    """Plain JSON types only: numpy scalars become floats/ints, floats are rounded, NaN/inf are refused."""
    if isinstance(value, dict):
        return {str(k): json_safe(v, digits) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v, digits) for v in value]
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if hasattr(value, "item") and not isinstance(value, (int, float)):  # numpy scalar
        return json_safe(value.item(), digits)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite number {value!r} in a functional report")
        return round(value, digits)
    raise TypeError(f"not JSON-serialisable: {type(value).__name__}")
