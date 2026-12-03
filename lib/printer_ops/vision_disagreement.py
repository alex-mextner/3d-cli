"""Debounce an unresolved strong detector/verifier disagreement.

This is a request for independent visual review, never evidence authorizing a
hardware pause. It uses the existing detector's critical level, not new model
thresholds, and requires multiple distinct frames spanning thirty seconds.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class DisagreementTracker:
    since: float | None = None
    signatures: set[int] = field(default_factory=set)
    last_signature: int | None = None
    confirmed: bool = False

    def reset(self) -> None:
        self.since = None
        self.signatures.clear()
        self.last_signature = None
        self.confirmed = False

    def update(self, *, qualifying: bool, now: float, jpeg: bytes) -> bool:
        if not qualifying:
            self.reset()
            return False
        if self.since is None or now < self.since:
            self.reset()
            self.since = now
        signature = hash(jpeg)
        changed = signature != self.last_signature
        self.last_signature = signature
        if len(self.signatures) < 3:
            self.signatures.add(signature)
        if changed and len(self.signatures) >= 3 and now - self.since >= 30.0:
            self.confirmed = True
        return self.confirmed and changed
