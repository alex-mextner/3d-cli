"""Regression cases found by independent review at asynchronous/action boundaries."""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from printer_ops.vision_review import VisionReviewer, review_candidate
from test_vision_review_contract import Backend, reviewed
from test_vision_review_runtime import Adapter, append_frames, archive


@pytest.fixture(autouse=True)
def mocked_storage_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("os.fsync", lambda _fd: None)


@pytest.mark.parametrize("verdict", ["CONFIRMED_FAILURE", "CLEAR"])
def test_expired_confirmation_can_review_new_captures_without_resetting_budget(tmp_path: Path, verdict: str) -> None:
    clock = [1000.0]

    class LateBackend(Backend):
        def complete_images(self, *args: Any, **kwargs: Any) -> Any:
            result = super().complete_images(*args, **kwargs)
            if self.calls == 1:
                clock[0] += 105.0
            return result

    backend, adapter, delivered = LateBackend(verdict), Adapter(), []
    reviewer = VisionReviewer("k1se", adapter_factory=lambda: adapter, deliver=delivered.extend,
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: clock[0])
    event = archive(tmp_path)
    reviewer.run_once(event)
    saved = json.loads((tmp_path / "state" / "k1se.json").read_text())
    assert saved["verdict"] == verdict and saved["action_submission"] == "not_qualifying"
    assert saved["decision_current"] is False
    assert delivered[0].kind == "vision_review_result"
    clock[0] = 1170.0
    append_frames(event, (1150.0, 1160.0))
    reviewer.run_once(event)
    assert backend.calls == 2
    assert delivered[-1].kind == ("vision_review_confirmed" if verdict == "CONFIRMED_FAILURE" else "vision_review_result")
    assert json.loads((tmp_path / "state" / "k1se.json").read_text())["attempts"] == 2
    assert adapter.pauses == 0


def test_shutdown_during_result_fsync_disarms_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import printer_ops.vision_review as runtime

    adapter, delivered = Adapter(), []
    reviewer = VisionReviewer("k1se", adapter_factory=lambda: adapter, deliver=delivered.extend,
                              model="anthropic/claude-sonnet-5-5", backend=Backend(),
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    original = runtime.write_json

    def stop_while_saving(path: Path, value: dict[str, Any]) -> None:
        if path.name == "result.json" and value.get("action_submission") == "pending_guard":
            assert reviewer.close(0)
        original(path, value)

    monkeypatch.setattr(runtime, "write_json", stop_while_saving)
    reviewer.run_once(archive(tmp_path))
    assert delivered == [] and adapter.pauses == 0
    saved = json.loads((tmp_path / "state" / "k1se.json").read_text())
    result = json.loads(Path(saved["result"]).read_text())
    assert result["dispatch_status"] == "shutdown" and result["action_submission"] == "not_submitted"


def test_same_filename_new_native_job_with_clock_behind_cannot_use_old_frames(tmp_path: Path) -> None:
    adapter, delivered, backend = Adapter(), [], Backend()
    adapter.job_id = "000070"  # New native job; the printer start clock remains behind host captures.
    reviewer = VisionReviewer("k1se", adapter_factory=lambda: adapter, deliver=delivered.extend,
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    reviewer.run_once(archive(tmp_path))  # capture-time identity is 00006F, not current 000070
    assert backend.calls == 0 and adapter.pauses == 0
    assert all(event.kind != "vision_review_confirmed" for event in delivered)
    saved = json.loads((tmp_path / "state" / "k1se.json").read_text())
    assert saved["status"] == "blocked"
    assert Path(saved["blocked_receipt"]).is_file()


def test_contract_independently_rejects_rebound_capture_identity(tmp_path: Path) -> None:
    from printer_ops.vision_review_contract import qualifies, write_json

    event, directory, request = reviewed(tmp_path)
    request["frames"][0]["native_job"]["job_id"] = "old-native-job"
    write_json(directory / "request.json", request)
    result = json.loads((directory / "result.json").read_text())
    result["request_sha256"] = hashlib.sha256((directory / "request.json").read_bytes()).hexdigest()
    write_json(directory / "result.json", result)
    assert not qualifies(event, now=1001.0)


def test_observation_segment_change_disarms_old_latched_archive(tmp_path: Path) -> None:
    started, release = threading.Event(), threading.Event()

    class PendingBackend(Backend):
        def complete_images(self, *args: Any, **kwargs: Any) -> Any:
            started.set()
            assert release.wait(3)
            return super().complete_images(*args, **kwargs)

    delivered: list[Any] = []
    reviewer = VisionReviewer("k1se", adapter_factory=Adapter, deliver=delivered.extend,
                              model="anthropic/claude-sonnet-5-5", backend=PendingBackend(),
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    event = archive(tmp_path)
    reviewer.observe([event], state="printing", filename="part.gcode", observed_job_id="observed-1")
    assert started.wait(2)
    reviewer.observe([], state="printing", filename="part.gcode", observed_job_id="observed-2")
    release.set()
    assert reviewer._thread is not None
    reviewer._thread.join(3)
    assert not reviewer._thread.is_alive()
    assert all(event.kind != "vision_review_confirmed" for event in delivered)
    assert reviewer._incident is None
    saved = json.loads((tmp_path / "state" / "k1se.json").read_text())
    assert json.loads(Path(saved["result"]).read_text())["dispatch_status"] == "segment_changed"
    reviewer.close()


def test_existing_evidence_backed_quality_concern_keeps_trigger_context(tmp_path: Path) -> None:
    class RecordingBackend(Backend):
        request: dict[str, Any]

        def complete_images(self, system: str, user: str, **kwargs: Any) -> Any:
            self.request = json.loads(user)
            return super().complete_images(system, user, **kwargs)

    backend = RecordingBackend("UNRESOLVED")
    event = replace(archive(tmp_path), kind="quality_low_visibility", text="Cannot see expected material")
    assert review_candidate(event)
    assert not review_candidate(replace(event, data={}))
    reviewer = VisionReviewer("k1se", adapter_factory=Adapter, deliver=lambda _events: None,
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    reviewer.run_once(event)
    assert backend.request["additional_context"]["trigger"]["kind"] == "quality_low_visibility"


def test_unknown_guarded_action_outcome_never_retries_same_job(tmp_path: Path) -> None:
    clock, backend = [1000.0], Backend()

    def unknown(_events: list[Any]) -> None:
        raise RuntimeError("callback failed after possible native action")

    reviewer = VisionReviewer("k1se", adapter_factory=Adapter, deliver=unknown,
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: clock[0])
    event = archive(tmp_path)
    reviewer.run_once(event)
    clock[0] = 1070.0
    append_frames(event, (1050.0, 1060.0))
    reviewer.run_once(event)
    assert backend.calls == 1
    saved = json.loads((tmp_path / "state" / "k1se.json").read_text())
    assert saved["action_submission"] == "unknown"


@pytest.mark.parametrize("verdict,expected", [("CLEAR", ["observed-1"]), ("CONFIRMED_FAILURE", ["observed-1"]), ("UNRESOLVED", [])])
def test_only_current_decisions_resolve_the_captured_early_layer_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, expected: list[str],
) -> None:
    reviewer = VisionReviewer("k1se", adapter_factory=Adapter, deliver=lambda _events: None,
                              model="anthropic/claude-sonnet-5-5", backend=Backend(verdict),
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    monkeypatch.setattr(reviewer, "_start", lambda target, argument: target(argument))
    event = replace(archive(tmp_path), kind="vision_early_layer_unverified")
    reviewer.observe([event], state="printing", filename="part.gcode", observed_job_id="observed-1")
    assert reviewer.resolved_segments() == expected
