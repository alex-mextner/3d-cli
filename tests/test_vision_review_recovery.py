"""Restart recovery preserves native admission facts and requires new current captures."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from printer_ops.vision_review import VisionReviewer
from printer_ops.vision_review_contract import write_json
from printer_ops.watch import Event
from test_vision_review_contract import Backend
from test_vision_review_runtime import Adapter, append_frames, archive


@pytest.fixture(autouse=True)
def mocked_storage_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("os.fsync", lambda _fd: None)


def admitted(events: list[Event]) -> dict[str, Any]:
    ident = events[0].data["review_request_id"]
    return {ident: {"review_request_id": ident, "printer": "k1se", "action_status": "actual_or_unknown"}}


def next_archive(tmp_path: Path) -> Event:
    parent = tmp_path / "new-observer"
    parent.mkdir()
    event = archive(parent)
    append_frames(event, (1050.0, 1060.0))
    index = Path(event.data["replay_dir"]) / "meta.jsonl"
    rows = [json.loads(line) for line in index.read_text().splitlines()]
    rows = [{**row, "observed_job_id": "observed-2"} for row in rows if row["captured_at"] >= 1050.0]
    index.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return replace(event, data={**event.data, "observed_job_id": "observed-2"}, ts=1060.0)


def test_pending_runtime_state_never_overwrites_terminal_action_result(tmp_path: Path) -> None:
    clock, backend = [1000.0], Backend()
    reviewer = VisionReviewer("k1se", adapter_factory=Adapter, deliver=admitted,
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: clock[0])
    event = archive(tmp_path)
    reviewer.run_once(event)
    saved = json.loads(reviewer.state_path.read_text())
    result_path = Path(saved["result"])
    final_bytes = result_path.read_bytes()
    write_json(reviewer.state_path, {**saved, "status": "pending"})
    clock[0] = 1070.0
    append_frames(event, (1050.0, 1060.0))
    reviewer.run_once(event)
    assert backend.calls == 1
    assert result_path.read_bytes() == final_bytes
    recovered = json.loads(reviewer.state_path.read_text())
    receipt = json.loads((result_path.parent / "recovery.json").read_text())
    assert recovered["action_submission"] == "actual_or_unknown"
    assert receipt["terminal_result_preserved"] is True


def test_crashed_pending_analysis_waits_until_its_bounded_native_deadline(tmp_path: Path) -> None:
    clock, backend = [1000.0], Backend("UNRESOLVED")
    reviewer = VisionReviewer("k1se", adapter_factory=Adapter, deliver=lambda _events: {},
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: clock[0], timeout=120.0)
    event = archive(tmp_path)
    reviewer.run_once(event)
    saved = json.loads(reviewer.state_path.read_text())
    write_json(reviewer.state_path, {**saved, "status": "pending", "native_deadline": 1125.0})
    write_json(Path(saved["result"]), {"status": "pending"})
    clock[0] = 1070.0
    append_frames(event, (1050.0, 1060.0))
    reviewer.run_once(event)
    assert backend.calls == 1
    recovered = json.loads(reviewer.state_path.read_text())
    assert recovered["retry_after"] == 1125.0
    clock[0] = 1130.0
    append_frames(event, (1110.0, 1120.0))
    reviewer.run_once(event)
    assert backend.calls == 2


@pytest.mark.parametrize("new_job", [False, True])
def test_restart_restores_unresolved_concern_only_for_same_native_job_using_new_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_job: bool,
) -> None:
    clock, adapter, backend = [1000.0], Adapter(), Backend("UNRESOLVED")
    options = {"adapter_factory": lambda: adapter, "deliver": lambda _events: {},
               "model": "anthropic/claude-sonnet-5-5", "backend": backend,
               "state_root": tmp_path / "state", "clock": lambda: clock[0]}
    first = VisionReviewer("k1se", **options)
    first.run_once(archive(tmp_path))
    previous = json.loads(first.state_path.read_text())
    previous_result = Path(previous["result"]).read_bytes()
    clock[0] = 1070.0
    if new_job:
        adapter.job_id = "000070"
    event = next_archive(tmp_path)
    restarted = VisionReviewer("k1se", **options)
    monkeypatch.setattr(restarted, "_start", lambda target, argument: target(argument))
    for _ in range(2):
        restarted.observe([], state="printing", filename="part.gcode", observed_job_id="observed-2",
                          replay_dir=Path(event.data["replay_dir"]))
    assert backend.calls == (1 if new_job else 2)
    assert Path(previous["result"]).read_bytes() == previous_result
    if not new_job:
        current = json.loads(restarted.state_path.read_text())
        request = json.loads(Path(current["request"]).read_text())
        assert current["attempts"] == 2 and current["incident_id"] == previous["incident_id"]
        assert all(Path(frame["source_path"]).parent == Path(event.data["replay_dir"]) for frame in request["frames"])
        assert all(frame["context"]["observed_job_id"] == "observed-2" for frame in request["frames"])
        assert request["additional_context"]["trigger"]["data"]["review_resumed_from"] == previous["request"]


@pytest.mark.parametrize("verdict,delivery", [("CLEAR", lambda _events: {}), ("CONFIRMED_FAILURE", admitted)])
def test_restart_does_not_reopen_cleared_or_hardware_admitted_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, delivery: Any,
) -> None:
    clock, backend = [1000.0], Backend(verdict)
    options = {"adapter_factory": Adapter, "deliver": delivery,
               "model": "anthropic/claude-sonnet-5-5", "backend": backend,
               "state_root": tmp_path / "state", "clock": lambda: clock[0]}
    first = VisionReviewer("k1se", **options)
    first.run_once(archive(tmp_path))
    clock[0] = 1070.0
    event = next_archive(tmp_path)
    restarted = VisionReviewer("k1se", **options)
    monkeypatch.setattr(restarted, "_start", lambda target, argument: target(argument))
    for _ in range(2):
        restarted.observe([], state="printing", filename="part.gcode", observed_job_id="observed-2",
                          replay_dir=Path(event.data["replay_dir"]))
    assert backend.calls == 1 and restarted._incident is None


@pytest.mark.parametrize("material_verified,expected_calls", [(False, 2), (True, 1)])
def test_assumed_above_layer_presence_cannot_clear_restored_early_concern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, material_verified: bool, expected_calls: int,
) -> None:
    clock, backend = [1000.0], Backend("UNRESOLVED")
    options = {"adapter_factory": Adapter, "deliver": lambda _events: {},
               "model": "anthropic/claude-sonnet-5-5", "backend": backend,
               "state_root": tmp_path / "state", "clock": lambda: clock[0]}
    event = replace(archive(tmp_path), kind="vision_early_layer_unverified")
    first = VisionReviewer("k1se", **options)
    first.run_once(event)
    clock[0] = 1070.0
    fresh = next_archive(tmp_path)
    restarted = VisionReviewer("k1se", **options)
    monkeypatch.setattr(restarted, "_start", lambda target, argument: target(argument))
    for _ in range(4):
        restarted.observe([], state="printing", filename="part.gcode", observed_job_id="observed-2",
                          replay_dir=Path(fresh.data["replay_dir"]), clear_at=1065.0, clear_sha256="f" * 64,
                          clear_material_verified=material_verified)
    assert backend.calls == expected_calls
    saved = json.loads(restarted.state_path.read_text())
    assert bool(saved.get("clear")) is material_verified
