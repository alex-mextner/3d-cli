"""vision_scorer_slot.py — the heavy pixel half of `3d printer vision`, loaded only while a print needs it (#715).

WHAT: `ScorerSlot` owns the FrameScorer (Obico ONNX session, CLIP verifier, tier (b) model: ~1.2 GB resident,
  1.6 GB at the peak). The always-on poller process stays a few tens of MB: the scorer is BUILT on the first poll
  that reports PRINTING (before that poll's frame is grabbed, so the frame is fresh) and RELEASED once the print is
  over (complete, cancelled, error) plus `grace_s` with no new print, or once the printer has been unreachable for
  `grace_s`. A printing or paused printer holds the scorer: a paused print is not over, and its detached-part
  baseline lives in the scorer.

WHY: before #715 `build_scorer` ran once at process start and the models stayed resident for days: an idle unit
  pinned 1.2 GB of swap per printer (host swap at 74%, which blocked unrelated gates) while a print needs the
  scorer for maybe an hour a day. The poller itself must stay: a print can start from the touchscreen, Fluidd, a
  slicer or Home Assistant at any moment and must be supervised from its first poll (#641).

HOW THE MEMORY COMES BACK: dropping the last reference frees the ONNX sessions; `gc.collect()` breaks reference
  cycles and `malloc_trim(0)` hands the freed heap back to the kernel (glibc keeps it otherwise, and the idle pages
  would then be pushed to swap, which is the very problem). The idle ceiling is 150 MB (RSS + swap).

INVARIANTS: stdlib only (no numpy / cv2 / onnxruntime at import: the scorer comes from the injected `build`);
  nothing here talks to a printer; the clock is injected (`now` of every call), only the build duration for the log
  line uses the real monotonic clock.
"""

from __future__ import annotations

import contextlib
import ctypes
import gc
import sys
import time
from collections.abc import Callable
from typing import Any, Protocol

from printer_ops.vision import FrameScore, PrintContext

DEFAULT_GRACE_S = 300.0  # no new print this long after the last one ended: release the models


class Scorer(Protocol):
    """What the slot needs of the scorer `build` returns (vision_detect.FrameScorer)."""

    context: PrintContext | None

    def reset_print(self) -> None: ...

    def __call__(self, jpeg: bytes) -> FrameScore: ...


def _stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def trim_heap() -> None:
    """Return freed heap pages to the kernel (glibc `malloc_trim`); a no-op where it does not exist."""
    gc.collect()
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


class ScorerSlot:
    """The scorer of one printer, built on demand. Pass `slot` as the monitor's `score`, `slot.reset_print` as the
    cycle's `reset_print`, and `slot.set_context` as its `set_context`; the cycle calls `poll` once per cycle."""

    def __init__(
        self,
        build: Callable[[], Scorer],
        *,
        printer: str,
        grace_s: float = DEFAULT_GRACE_S,
        log: Callable[[str], None] = _stderr,
        release_hook: Callable[[], None] = trim_heap,
    ) -> None:
        self._build = build
        self.printer = printer
        self.grace_s = grace_s
        self.log = log
        self._release_hook = release_hook
        self._scorer: Scorer | None = None
        self._context: PrintContext | None = None
        self.last_active: float | None = None  # last poll that saw a printing or paused job
        self.built_count = 0

    @property
    def built(self) -> bool:
        return self._scorer is not None

    @property
    def scorer(self) -> Scorer | None:
        """The live scorer, or None while released (`--once` reads its detector state after a frame)."""
        return self._scorer

    def ensure(self) -> Scorer:
        if self._scorer is None:
            t0 = time.monotonic()
            scorer = self._build()
            scorer.context = self._context
            self._scorer = scorer
            self.built_count += 1
            self.log(
                f"{self.printer}: scorer loaded in {time.monotonic() - t0:.1f} s (a print is running)"
            )
        return self._scorer

    def release(self, why: str) -> None:
        if self._scorer is None:
            return
        self._scorer = None
        self._release_hook()
        self.log(f"{self.printer}: scorer released ({why}); the poller idles without models")

    def poll(self, *, active: bool, printing: bool, now: float) -> None:
        """One cycle. `active`: the printer answered and reports PRINTING or PAUSED; `printing`: it prints (frames
        are scored this cycle). Builds on the printing edge, releases after the grace period."""
        if active:
            self.last_active = now
        if printing:
            self.ensure()
            return
        if self._scorer is not None and not active:
            idle_for = now - (self.last_active if self.last_active is not None else now)
            if idle_for >= self.grace_s:
                self.release(f"no print for {idle_for:.0f} s")

    # ---- the pieces the monitor and the cycle call -------------------------------------------------

    def __call__(self, jpeg: bytes) -> FrameScore:
        return self.ensure()(jpeg)

    def reset_print(self) -> None:
        """A new print: forget the scorer's per-print references. A scorer not built yet is born clean."""
        if self._scorer is not None:
            self._scorer.reset_print()

    def set_context(self, ctx: PrintContext | None) -> None:
        self._context = ctx
        if self._scorer is not None:
            self._scorer.context = ctx

    def state(self) -> dict[str, Any]:
        return {"loaded": self.built, "loads": self.built_count, "grace_s": self.grace_s}
