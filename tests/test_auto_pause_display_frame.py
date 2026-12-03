"""A pause notice displays the marked capture without duplicating the raw decision input."""
from __future__ import annotations

from pathlib import Path

import pytest
from test_printer_auto_pause import Clock, FakePrinter, detached, pauser

from printer_ops.auto_pause import AutoPauser
from printer_ops.subscriptions import frames_of
from printer_ops.watch_sinks import tg_frames


@pytest.mark.parametrize("display_exists", [True, False])
def test_pause_notice_prefers_display_without_changing_raw_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, display_exists: bool,
) -> None:
    raw, display = tmp_path / "raw.jpg", tmp_path / "marked.jpg"
    raw.write_bytes(b"original camera capture")
    if display_exists:
        display.write_bytes(b"capture with marked failure")
    event = detached(raw_frame=str(raw), frame=str(display), frames=[str(raw)])
    printer, clock = FakePrinter(), Clock()
    monkeypatch.setattr(AutoPauser, "_journal", lambda *_args, **_kwargs: None)

    result = pauser(printer, clock, tmp_path / "claims").pause([event])

    assert result is not None and result.outcome == "paused" and printer.pauses == 1
    chosen = str(display if display_exists else raw)
    assert result.frame == chosen
    assert tg_frames([event, result.to_event()]) == [chosen]
    assert frames_of(event)[0] == str(raw)
    assert raw.read_bytes() == b"original camera capture"
