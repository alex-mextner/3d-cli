"""Ordinary detector alarms use the same native acquisition proof as camera reviews."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from test_printer_auto_pause import FILE, JOB, NOW, START, Clock, FakePrinter, detached, pauser, spaghetti

from printer_ops import auto_pause
from printer_ops.auto_pause import qualifying_event
from printer_ops.base import JobRecord
from printer_ops.vision_capture_job import CaptureJob, binding_metadata
from printer_ops.watch import Event


def captured_event(make: Callable[..., Event] = detached, *, native_start: float = START) -> Event:
    before = CaptureJob(JOB, FILE, native_start, NOW - 11)
    after = CaptureJob(JOB, FILE, native_start, NOW - 9)
    data = binding_metadata(before, after, NOW - 10)
    return make(ts=NOW - 10, frame_captured_at=NOW - 10, **data)


def test_bound_ordinary_capture_uses_native_identity_across_clock_domains(tmp_path: Path) -> None:
    printer, clock = FakePrinter(), Clock()
    native_start = NOW + 10000
    printer.record = JobRecord(FILE, "in_progress", native_start, 0.0, 0.0, JOB)
    guard = pauser(printer, clock, tmp_path / "claims")
    result = guard.pause([captured_event(native_start=native_start)])
    assert result is not None and result.outcome == "paused" and printer.pauses == 1
    assert result.action_status == "actual_or_unknown" and result.retry_reason is None
    assert result.job_start == native_start
    assert result.to_event().data["action_status"] == "actual_or_unknown"
    printer.state = "printing"
    duplicate = guard.pause([captured_event(native_start=native_start)])
    assert duplicate is not None and duplicate.action_status == "previous_claim"
    assert duplicate.retry_reason is None
    assert printer.pauses == 1


@pytest.mark.parametrize("make", [detached, spaghetti])
def test_same_filename_capture_switch_is_known_unsent_without_suppressing_alarm(
    tmp_path: Path, make: Callable[..., Event],
) -> None:
    printer, clock = FakePrinter(), Clock()
    event = captured_event(make)
    event.data["native_binding"]["after"]["job_id"] = "00006E"
    assert qualifying_event([event], now=NOW) is event
    claims = tmp_path / "claims"
    result = pauser(printer, clock, claims).pause([event])
    assert result is not None and result.outcome == "skipped"
    assert result.action_status == "known_unsent" and printer.pauses == 0
    assert result.retry_reason == "capture_binding"
    assert (result.job_id, result.filename, result.job_start) == (JOB, FILE, START)
    assert result.to_event().data["action_status"] == "known_unsent"
    assert result.to_event().data["retry_reason"] == "capture_binding"
    assert result.to_event().data["job_start"] == START
    assert not claims.exists()


@pytest.mark.parametrize("audit_fails", [False, True])
def test_native_binding_is_rechecked_after_exclusive_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_fails: bool,
) -> None:
    printer, clock = FakePrinter(), Clock()
    event = captured_event()
    original = printer.history
    reads = 0
    def history(limit: int) -> list[JobRecord]:
        nonlocal reads
        reads += 1
        if reads == 2:
            event.data["native_binding_error"] = "native binding became unavailable"
        return original(limit)
    def failed_audit(*_args: object) -> None:
        raise OSError("mock refusal audit failure")
    monkeypatch.setattr(printer, "history", history)
    if audit_fails:
        monkeypatch.setattr(auto_pause, "_write_result", failed_audit)
    claims = tmp_path / "claims"
    result = pauser(printer, clock, claims).pause([event])
    assert result is not None and result.outcome == "skipped" and printer.pauses == 0
    assert result.action_status == ("previous_claim" if audit_fails else "known_unsent")
    assert result.retry_reason == (None if audit_fails else "capture_binding")
    assert (result.job_id, result.filename, result.job_start) == (JOB, FILE, START)
    assert (claims / f"u1-{JOB}.json").exists() == audit_fails


def test_not_printing_refusal_cannot_rearm_ordinary_critical(tmp_path: Path) -> None:
    printer, clock = FakePrinter(), Clock()
    printer.state = "paused"
    result = pauser(printer, clock, tmp_path / "claims").pause([captured_event()])
    assert result is not None and result.action_status == "known_unsent"
    assert result.retry_reason is None and result.job_start is None
    assert printer.pauses == 0
