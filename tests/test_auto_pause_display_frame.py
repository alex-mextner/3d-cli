"""The native pause result chooses a usable display image and leaves original evidence untouched."""
from __future__ import annotations

from pathlib import Path

import pytest
from test_printer_auto_pause import Clock, FakePrinter, detached, pauser

from printer_ops.auto_pause import AutoPauser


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
    assert result.to_event().data["frame"] == chosen
    assert event.data["raw_frame"] == str(raw)
    assert event.data["frames"] == [str(raw)]
    assert raw.read_bytes() == b"original camera capture"
