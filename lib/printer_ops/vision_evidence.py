"""Fresh evidence admission and a warning-only fast path; never printer control."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

MAX_AGE_S = 30.0


def fresh_timestamp(captured: float, modified: float | None, now: float) -> bool:
    stamps = [captured, now] + ([] if modified is None else [modified])
    if any(
        isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
        for x in stamps
    ):
        return False
    source = captured if modified is None else modified
    return -2.0 <= now - source <= MAX_AGE_S and -2.0 <= now - captured <= MAX_AGE_S


@dataclass
class FastEvidence:
    """Two of three strong *verified* fresh unique observations, within 30 seconds.

    q is a weighted sum, NOT a probability. This is an early inspection warning;
    critical pause policy remains the existing conservative tracker. Duplicate frames
    and clock/gap discontinuities cannot manufacture confirmation.
    """

    threshold: float = 1.2
    window_s: float = 30.0
    rows: deque[tuple[float, int, bool]] = field(
        default_factory=lambda: deque(maxlen=3)
    )
    recent: deque[int] = field(default_factory=lambda: deque(maxlen=64))
    active: bool = False
    misses: int = 0

    def reset(self) -> None:
        self.rows.clear()
        self.recent.clear()
        self.active = False
        self.misses = 0

    def update(self, digest: int, now: float, q: float | None) -> bool:
        if self.rows and (
            now <= self.rows[-1][0] or now - self.rows[-1][0] > self.window_s
        ):
            self.reset()
        if digest in self.recent:
            return self.active
        self.recent.append(digest)
        strong = q is not None and math.isfinite(q) and q >= self.threshold
        self.rows.append((now, digest, strong))
        while self.rows and now - self.rows[0][0] > self.window_s:
            self.rows.popleft()
        self.misses = 0 if strong else self.misses + 1
        if sum(row[2] for row in self.rows) >= 2:
            self.active = True
        if self.misses >= 2:
            self.active = False
        return self.active
