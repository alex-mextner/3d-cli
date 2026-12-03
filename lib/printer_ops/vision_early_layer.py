"""Persist an observed first-layer uncertainty for independent visual review.

This uses existing quality visibility/presence measurements and the printer's
commanded-extrusion counter. It is neither an adhesion classifier nor an automatic pause rule.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from printer_ops.vision import Finding, Frame, PrintContext

KIND = "vision_early_layer_unverified"
CONFIRM_CAPTURES = 3


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


@dataclass
class EarlyLayerWatch:
    pending: bool = False
    confirmed: bool = False
    resolved: bool = False
    previous_filament: float | None = None
    signatures: set[str] = field(default_factory=set)
    last_capture_at: float | None = None
    phase_completed: bool = False
    last_quality: dict[str, Any] = field(default_factory=dict)
    last_z: float | None = None

    def reset(self) -> None:
        self._clear(resolved=False)
        self.previous_filament = None

    def resolve(self) -> None:
        self._clear(resolved=True)

    def _clear(self, *, resolved: bool) -> None:
        self.pending = self.confirmed = False
        self.resolved = resolved
        self.signatures.clear()
        self.last_capture_at = None
        self.phase_completed = False
        self.last_quality = {}
        self.last_z = None

    def _extruding(self, filament: float | None) -> bool:
        current = _number(filament)
        previous, self.previous_filament = self.previous_filament, current
        return current is not None and previous is not None and current > previous

    def update(
        self,
        frame: Frame,
        context: PrintContext | None,
        filename: str | None,
        quality: dict[str, Any] | None,
        filament: float | None,
        *,
        visible: bool,
    ) -> list[Finding]:
        extruding = self._extruding(filament)
        if context is None or context.filename != filename or quality is None:
            return self._finding()
        z, limit = _number(context.z), _number(quality.get("first_layer_z"))
        if z is None or limit is None:
            return self._finding()
        self.last_quality, self.last_z = dict(quality), z
        if visible and quality.get("presence_observed") is True:
            self._clear(resolved=True)
            return []
        if self.resolved:
            return []
        unverified = self._unverified(quality)
        if visible and extruding and unverified:
            self.pending = True
            self.phase_completed = self.phase_completed or z > limit
            self._capture(frame)
        return self._finding()

    @staticmethod
    def _unverified(quality: dict[str, Any]) -> bool:
        basis = quality.get("presence_basis")
        return (
            basis in {"first_layer_baseline", "first_layer_comparison", "assumed_above_first_layers"}
            and quality.get("presence_observed") is not True
        ) or (basis == "visibility_unavailable" and quality.get("status") == "blind")

    def _capture(self, frame: Frame) -> None:
        if self.last_capture_at is not None and frame.ts <= self.last_capture_at:
            return
        digest = hashlib.sha256(frame.jpeg).hexdigest()
        self.last_capture_at = frame.ts
        if len(self.signatures) < CONFIRM_CAPTURES:
            self.signatures.add(digest)
        self.confirmed = len(self.signatures) >= CONFIRM_CAPTURES

    def blocks_detector_clear(self, quality: dict[str, Any] | None) -> bool:
        if self.pending:
            return True
        if quality is None:
            return False
        if quality.get("status") == "blind":
            return True
        return not self.resolved and (
            quality.get("presence_observed") is False or self._unverified(quality)
        )

    def evidence(self) -> dict[str, Any]:
        return {
            "pending": self.pending,
            "confirmed": self.confirmed,
            "resolved": self.resolved,
            "distinct_extruding_captures": len(self.signatures),
            "phase_completed": self.phase_completed,
            "z": self.last_z,
            "quality": dict(self.last_quality),
        }

    def _finding(self) -> list[Finding]:
        if not self.confirmed:
            return []
        from printer_ops.vision import WARNING, Finding

        return [
            Finding(
                KIND,
                WARNING,
                "the early layer has not been visually verified despite increasing commanded extrusion; "
                "inspect the original frames independently. This is uncertainty, not confirmed detachment",
                {
                    **self.evidence(),
                    "review_required": True,
                    "confirmation": "unresolved",
                },
            )
        ]
