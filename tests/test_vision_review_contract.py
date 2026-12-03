"""A model answer cannot bypass durable evidence, native receipts or current-job guards."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from ai.omp_images import inspect_receipt


class Backend:
    def __init__(self, verdict: str = "CONFIRMED_FAILURE", *, fail: bool = False) -> None:
        self.verdict = verdict
        self.fail = fail
        self.calls = 0

    def complete_images(self, _system: str, user: str, *, images: list[Path],
                        model: str, timeout: float) -> Any:
        self.calls += 1
        request = json.loads(user)
        frames = [hashlib.sha256(path.read_bytes()).hexdigest() for path in images]
        answer = {"request_id": request["request_id"], "printer": request["printer"],
                  "frame_sha256": frames, "verdict": self.verdict,
                  "failure_type": "spaghetti" if self.verdict == "CONFIRMED_FAILURE" else None,
                  "reason": "Loose strands visible in both images"}
        rows = [
            {"type": "message_end", "message": {"role": "user", "content": [
                {"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(path.read_bytes()).decode()}
                for path in images]}},
            {"type": "message_end", "message": {"role": "assistant", "provider": "anthropic",
             "model": "claude-sonnet-5-5", "stopReason": "stop",
             "content": [{"type": "text", "text": json.dumps(answer)}]}},
            {"type": "agent_end", "isTerminal": True},
        ]
        return inspect_receipt("\n".join(json.dumps(row) for row in rows),
                               1 if self.fail else 0, tuple(frames), model)


def native_binding(captured: float) -> dict[str, Any]:
    identity = {"job_id": "00006F", "filename": "part.gcode", "start_time": 900.0}
    return {"method": "native_history_before_after", "captured_at": captured,
            "before": {**identity, "checked_at": captured - 0.01},
            "after": {**identity, "checked_at": captured + 0.01}}


def case(tmp_path: Path, *, mode: str = "live") -> tuple[Path, dict[str, Any]]:
    from printer_ops.vision_review_contract import write_json

    directory = tmp_path / "request-1"
    directory.mkdir()
    frames = []
    for index, captured in enumerate((970.0, 990.0)):
        path = directory / f"frame-{index}.raw.jpg"
        path.write_bytes(f"unique raw image {index}".encode())
        frames.append({"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                       "captured_at": captured, "source_modified": captured, "kind": "raw",
                       "native_job": {"job_id": "00006F", "filename": "part.gcode", "start_time": 900.0},
                       "native_binding_error": None, "native_binding": native_binding(captured)})
    request = {"schema": 1, "request_id": "request-1", "mode": mode, "printer": "k1se",
               "model": "anthropic/claude-sonnet-5-5", "created_at": 995.0,
               "job": {"job_id": "00006F", "filename": "part.gcode", "start_time": 900.0},
               "frames": frames, "evidence_manifest": str(tmp_path / "capture.json")}
    write_json(directory / "request.json", request)
    return directory, request


def reviewed(tmp_path: Path, *, verdict: str = "CONFIRMED_FAILURE", mode: str = "live",
             failed: bool = False) -> tuple[Any, Path, dict[str, Any]]:
    from printer_ops.vision_review_decision import perform_review, result_event

    directory, request = case(tmp_path, mode=mode)
    result = perform_review(directory / "request.json", Backend(verdict, fail=failed), now=lambda: 1000.0)
    return result_event(directory / "request.json", result), directory, request


def test_confirmed_review_requires_saved_exact_native_image_receipt(tmp_path: Path) -> None:
    from printer_ops.vision_review_contract import qualifies

    event, directory, _ = reviewed(tmp_path)
    assert event.kind == "vision_review_confirmed" and event.ts == 990.0
    assert event.data["expected_job_id"] == "00006F"
    assert event.data["expected_job_start"] == 900.0
    assert qualifies(event, now=1001.0)
    assert (directory / "request.json").is_file()
    assert (directory / "result.json").is_file()
    assert (directory / "native-events.jsonl").is_file()


@pytest.mark.parametrize("verdict,mode,failed", [
    ("UNRESOLVED", "live", False), ("CLEAR", "live", False),
    ("CONFIRMED_FAILURE", "historical", False), ("CONFIRMED_FAILURE", "live", True),
])
def test_unknown_clear_historical_and_failed_calls_never_authorize_pause(
    tmp_path: Path, verdict: str, mode: str, failed: bool,
) -> None:
    from printer_ops.vision_review_contract import qualifies

    event, _, _ = reviewed(tmp_path, verdict=verdict, mode=mode, failed=failed)
    assert event.kind == "vision_review_result"
    assert not qualifies(event, now=1001.0)


@pytest.mark.parametrize("mutation", ["frame", "request", "native", "result", "future", "old", "job"])
def test_changed_or_stale_evidence_invalidates_confirmation(tmp_path: Path, mutation: str) -> None:
    from dataclasses import replace

    from printer_ops.vision_review_contract import qualifies

    event, directory, request = reviewed(tmp_path)
    if mutation == "frame":
        Path(request["frames"][0]["path"]).write_bytes(b"changed")
    elif mutation in {"request", "result"}:
        path = directory / f"{mutation}.json"
        value = json.loads(path.read_text())
        value["request_id"] = "different"
        path.write_text(json.dumps(value))
    elif mutation == "native":
        (directory / "native-events.jsonl").write_text('{"verdict":"CONFIRMED_FAILURE"}\n')
    elif mutation == "future":
        event = replace(event, ts=1002.0)
    elif mutation == "job":
        event = replace(event, data={**event.data, "expected_job_id": "different"})
    assert not qualifies(event, now=1200.0 if mutation == "old" else 1001.0)


@pytest.fixture(autouse=True)
def mocked_storage_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    """These unit tests check receipts and lifecycle; real storage flush is exercised by native replay."""
    monkeypatch.setattr("os.fsync", lambda _fd: None)
