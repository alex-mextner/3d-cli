"""A fresh critical camera observation must survive reprints and unsent binding failures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from printer_ops.auto_pause import AutoPauser
from printer_ops.base import JobRecord, PrinterCommError
from printer_ops.subscriptions import DeliveryState
from printer_ops.vision import Finding, FrameScore
from printer_ops.watch import CRITICAL
from printer_ops.watch_sinks import Dispatcher
from test_printer_vision_cycle import FILE, T0, Clock, Rig


@pytest.fixture(autouse=True)
def mocked_storage_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    # These tests cover decision routing; archive durability has its own fault tests.
    monkeypatch.setattr("os.fsync", lambda _fd: None)


def detached_score() -> FrameScore:
    return FrameScore(
        0.0,
        findings=[
            Finding(
                "vision_part_detached",
                CRITICAL,
                "detected detachment",
                {"confidence": "high"},
            ),
        ],
    )


def protection_rig(tmp_path: Path, *, baseline: bool = False) -> Rig:
    scores = [FrameScore(0.0)] if baseline else []

    def score(_jpeg: bytes) -> FrameScore:
        return scores.pop(0) if scores else detached_score()

    clock = Clock()
    dispatcher = Dispatcher(
        clock=clock
    )  # Real 10-minute notification dedup remains enabled.
    rig = Rig(tmp_path / "rig", score=score, dispatcher=dispatcher, clock=clock)
    rig.monitor.evidence_dir = tmp_path / "evidence"
    rig.cycle.bind_native_job = True
    rig.printer.record = JobRecord(FILE, "in_progress", T0 - 100.0, job_id="A")
    pauser = AutoPauser(
        "u1",
        adapter=lambda: rig.printer,
        claim_dir=tmp_path / "claims",
        clock=clock,
        sleep=clock.advance,
    )
    dispatcher.pausers["u1"] = pauser
    dispatcher.pause_ledgers["u1"] = DeliveryState()
    rig.print_file()
    return rig


def test_reprint_finding_reaches_protection_inside_notification_dedup(
    tmp_path: Path,
) -> None:
    rig = protection_rig(tmp_path)
    first = rig.tick()
    assert rig.printer.pauses == 1
    rig.printer.record = JobRecord(FILE, "in_progress", T0 + 10.0, job_id="B")
    rig.print_file()
    second = rig.tick()
    assert second.new_print
    first_key = next(e.key for e in first.events if e.kind == "vision_part_detached")
    second_key = next(e.key for e in second.events if e.kind == "vision_part_detached")
    assert first_key != second_key
    assert rig.printer.pauses == 2


def test_duplicate_bytes_keep_live_binding_time_and_original_archive_time(
    tmp_path: Path,
) -> None:
    rig = protection_rig(tmp_path, baseline=True)
    rig.camera.payload = lambda: b"same-camera-jpeg"
    baseline = rig.tick()
    result = rig.tick()
    event = next(e for e in result.events if e.kind == "vision_part_detached")
    assert event.data["frame_captured_at"] == result.frame.ts == event.ts
    assert event.data["evidence_captured_at"] == baseline.frame.ts < event.ts
    manifest = json.loads(Path(event.data["evidence_manifest"]).read_text())
    assert manifest["captured_at"] == baseline.frame.ts
    assert len(list((tmp_path / "evidence").rglob("*.raw.jpg"))) == 1
    assert rig.printer.pauses == 1


def test_first_native_binding_adopts_identity_without_restarting_monitor(
    tmp_path: Path,
) -> None:
    rig = protection_rig(tmp_path, baseline=True)
    rig.monitor.score = lambda _raw: FrameScore(0.0)
    rig.printer.record = None
    assert rig.tick().new_print
    segment = rig.monitor.observed_job_id
    rig.printer.record = JobRecord(FILE, "in_progress", T0 - 100.0, job_id="A")
    second = rig.tick()
    assert not second.new_print
    assert rig.monitor.observed_job_id == segment
    assert rig.resets == 1 and rig.monitor.tracker.frames == 2


def test_capture_binding_refusal_reoffers_current_finding_on_fresh_frame(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = protection_rig(tmp_path, baseline=True)
    rig.tick()
    history = rig.printer.history
    calls = 0

    def one_transient_failure(limit: int) -> list[JobRecord]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("one capture history timeout")
        return history(limit)

    monkeypatch.setattr(rig.printer, "history", one_transient_failure)
    refused = rig.tick()
    original = next(e for e in refused.events if e.kind == "vision_part_detached")
    assert rig.printer.pauses == 0 and original.data["native_binding_error"]
    following = rig.tick()
    assert rig.printer.pauses == 1
    retried = next(e for e in following.events if e.kind == "vision_part_detached")
    assert retried.key != original.key
    assert retried.data["protection_retry_of"] == original.key
    assert retried.data["raw_sha256"] != original.data["raw_sha256"]
    assert retried.data["native_binding_error"] is None
    rig.tick()
    assert rig.printer.pauses == 1


def test_pending_capture_retry_waits_for_distinct_valid_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = protection_rig(tmp_path, baseline=True)
    rig.tick()
    history = rig.printer.history
    fail_next = [True]

    def intermittent_history(limit: int) -> list[JobRecord]:
        if fail_next[0]:
            fail_next[0] = False
            raise RuntimeError("capture history timeout")
        return history(limit)

    monkeypatch.setattr(rig.printer, "history", intermittent_history)
    refused = rig.tick()
    rig.camera.payload = lambda: refused.frame.jpeg
    duplicate = rig.tick()
    assert not duplicate.events and rig.printer.pauses == 0
    rig.camera.payload = None
    fail_next[0] = True
    invalid = rig.tick()
    assert invalid.native_binding_error and not invalid.events
    assert rig.printer.pauses == 0
    valid = rig.tick()
    assert len([e for e in valid.events if e.kind == "vision_part_detached"]) == 1
    assert rig.printer.pauses == 1


@pytest.mark.parametrize("policy,dry_run", [("off", False), ("critical-only", True)])
def test_disabled_protection_never_rearms_notifications(
    tmp_path: Path,
    policy: str,
    dry_run: bool,
) -> None:
    rig = protection_rig(tmp_path)
    dispatcher = rig.cycle.dispatcher
    assert isinstance(dispatcher, Dispatcher)
    disabled = Dispatcher(clock=dispatcher.clock)
    disabled.add_settings(
        "u1", {"pause_policy": policy, "sinks": [], "min_severity": "info",
               "dedup_s": 600.0, "agent_fallback": False}, dry_run=dry_run,
    )
    rig.cycle.dispatcher = disabled
    assert any(e.kind == "vision_part_detached" for e in rig.tick().events)
    assert rig.tick().events == []
    assert rig.printer.pauses == 0


def test_actual_or_unknown_pause_attempt_never_rearms_camera_episode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = protection_rig(tmp_path)

    def unknown_pause() -> None:
        rig.printer.pauses += 1
        raise RuntimeError("response lost after native pause entry")

    monkeypatch.setattr(rig.printer, "pause", unknown_pause)
    assert any(e.kind == "vision_part_detached" for e in rig.tick().events)
    assert rig.printer.pauses == 1
    assert rig.tick().events == []
    assert rig.printer.pauses == 1


def test_previous_pause_claim_never_rearms_camera_episode(tmp_path: Path) -> None:
    rig = protection_rig(tmp_path)
    claims = tmp_path / "claims"
    claims.mkdir()
    (claims / "u1-A.json").write_text('{"outcome": "pause_requested"}\n')
    assert any(e.kind == "vision_part_detached" for e in rig.tick().events)
    assert rig.tick().events == []
    assert rig.printer.pauses == 0


@pytest.mark.parametrize("failed_read", [3, 4])
def test_native_read_exception_before_pause_retries_with_new_same_job_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_read: int,
) -> None:
    rig = protection_rig(tmp_path, baseline=True)
    rig.tick()
    history = rig.printer.history
    calls = 0

    def history_fails_after_capture(limit: int) -> list[JobRecord]:
        nonlocal calls
        calls += 1
        if calls == failed_read:
            raise PrinterCommError(
                "one action-stage history timeout", command="printer history"
            )
        return history(limit)

    monkeypatch.setattr(rig.printer, "history", history_fails_after_capture)
    refused = rig.tick()
    event = next(e for e in refused.events if e.kind == "vision_part_detached")
    assert event.data["native_binding_error"] is None
    assert event.data["native_job_id"] == "A"
    assert rig.printer.pauses == 0
    following = rig.tick()
    assert rig.printer.pauses == 1
    retried = next(e for e in following.events if e.kind == "vision_part_detached")
    assert retried.data["protection_retry_of"] == event.key
    assert retried.data["native_job_id"] == "A"
