"""Test harness: `3d printer vision` (lib/vision_detect.py main) in a real subprocess with the model-touching
functions replaced by fakes, so the live loop, its signals, its lock and its lazy scorer run end to end against a
loopback fake printer without onnxruntime or a weights download. Used by test_printer_vision_live.py."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import vision_detect  # noqa: E402
from printer_ops.vision import FrameScore  # noqa: E402


class FakeScorer:
    geometry = None
    fixed_bed = None
    model = None
    context = None

    def reset_print(self) -> None:
        pass

    def __call__(self, jpeg: bytes) -> FrameScore:
        return FrameScore(0.0, [], 90.0)


def build(*args: Any, **kwargs: Any) -> FakeScorer:
    return FakeScorer()


if __name__ == "__main__":
    vision_detect.preflight_scorer = lambda *a, **k: None  # type: ignore[assignment]
    vision_detect.build_scorer = build  # type: ignore[assignment]
    sys.exit(vision_detect.main(sys.argv[1:]))
