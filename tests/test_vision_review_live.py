"""The OMP coordinator belongs only to a continuing live camera loop."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from test_printer_vision_cycle import _live_args, _live_boundary


def test_live_loop_observes_after_cycle_and_closes_review_before_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    live = _live_boundary(monkeypatch, tmp_path)
    trace = live.recorder.trace
    observed: list[dict[str, Any]] = []

    class Reviewer:
        def status(self) -> dict[str, Any]:
            return {"enabled": True, "state": "waiting", "verdict": None}

        def observe(self, events: list[Any], **kwargs: Any) -> None:
            assert live.printer.polls == 1
            observed.append(kwargs)
            trace.append("review-observe")

        def resolved_segments(self) -> list[str]:
            return []

        def close(self) -> bool:
            trace.append("review-close")
            return True

    monkeypatch.setattr("printer_ops.vision_review.build_reviewer", lambda *_args, **_kwargs: Reviewer())
    assert live.module.run_live(_live_args()) == 0
    assert len(observed) == 1
    assert trace[-3:] == ["review-observe", "review-close", "close"]


def test_once_has_no_review_factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any) -> None:
    live = _live_boundary(monkeypatch, tmp_path)

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("one-shot image scoring must not create live OMP review coordination")

    monkeypatch.setattr("printer_ops.vision_review.build_reviewer", forbidden)
    assert live.module.run_live(_live_args(once=True)) == 0
    capsys.readouterr()


def test_dry_run_does_not_construct_native_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from printer_ops.vision_review import build_reviewer

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("dry-run must not construct an OMP model client")

    monkeypatch.setattr("ai.backends.OmpBackend", forbidden)
    config = {"omp_review": {"enabled": True, "model": "anthropic/claude-sonnet-5-5"}}
    assert build_reviewer(SimpleNamespace(name="k1se"), None, cfg=config, dry_run=True) is None
