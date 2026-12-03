"""Live vision analysis is asynchronous, deduplicated and never widens model tools."""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from printer_ops.watch import Event
from test_vision_review_contract import Backend, native_binding


class Adapter:
    def __init__(self) -> None:
        self.active = True
        self.job_id = "00006F"
        self.pauses = 0

    def status(self) -> Any:
        return SimpleNamespace(state="printing" if self.active else "standby", filename="part.gcode")

    def history(self, _count: int) -> list[Any]:
        return [SimpleNamespace(job_id=self.job_id, status="in_progress", filename="part.gcode", start_time=900.0)]


def archive(tmp_path: Path) -> Event:
    directory = tmp_path / "evidence"
    directory.mkdir()
    rows = []
    for index, stamp in enumerate((970.0, 990.0)):
        frame = directory / f"{index}.raw.jpg"
        frame.write_bytes(f"camera pixels {index}".encode())
        rows.append({"evidence_version": 1, "printer": "k1se", "file": "part.gcode", "state": "printing",
                     "frame": frame.name, "raw_sha256": hashlib.sha256(frame.read_bytes()).hexdigest(),
                     "captured_at": stamp, "source_modified": stamp, "observed_job_id": "observed-1",
                     "native_job_id": "00006F", "native_job_file": "part.gcode", "native_job_start": 900.0,
                     "native_binding_error": None, "native_binding": native_binding(stamp)})
    (directory / "meta.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return Event("k1se", "vision_detector_disagreement", "warning", "persistent disagreement",
                 {"review_required": True, "observed_job_id": "observed-1", "replay_dir": str(directory), "evidence_manifest": str(directory / "capture.json")},
                 key="k1se:uncertain:1", ts=990.0)


def test_analysis_does_not_block_the_cycle_and_reuses_incident_claim(tmp_path: Path) -> None:
    from printer_ops.vision_review import VisionReviewer

    started, release = threading.Event(), threading.Event()

    class SlowBackend(Backend):
        def complete_images(self, *args: Any, **kwargs: Any) -> Any:
            started.set()
            assert release.wait(3)
            return super().complete_images(*args, **kwargs)

    backend, adapter, delivered = SlowBackend(), Adapter(), []
    event = archive(tmp_path)
    reviewer = VisionReviewer("k1se", adapter_factory=lambda: adapter, deliver=delivered.extend,
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    reviewer.observe([event], state="printing", filename="part.gcode", observed_job_id="observed-1")
    assert started.wait(2)
    reviewer.observe([event], state="printing", filename="part.gcode", observed_job_id="observed-1")
    assert delivered == []
    release.set()
    assert reviewer.close(3) is True
    # close disarms pending actuation; the genuine decision is still saved.
    assert delivered == []
    assert backend.calls == 1
    state = json.loads((tmp_path / "state" / "k1se.json").read_text())
    assert Path(state["result"]).is_file()


def test_finished_review_dispatches_only_bound_confirmation(tmp_path: Path) -> None:
    from printer_ops.vision_review import VisionReviewer

    adapter, delivered, backend = Adapter(), [], Backend()
    reviewer = VisionReviewer("k1se", adapter_factory=lambda: adapter, deliver=delivered.extend,
                              model="anthropic/claude-sonnet-5-5", backend=backend,
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    reviewer.run_once(archive(tmp_path))
    assert backend.calls == 1 and len(delivered) == 1
    assert delivered[0].kind == "vision_review_confirmed"
    assert delivered[0].data["expected_job_id"] == adapter.job_id
    assert adapter.pauses == 0


def test_job_change_during_review_never_dispatches_confirmation(tmp_path: Path) -> None:
    from printer_ops.vision_review import VisionReviewer

    adapter, delivered = Adapter(), []

    class NewJobBackend(Backend):
        def complete_images(self, *args: Any, **kwargs: Any) -> Any:
            value = super().complete_images(*args, **kwargs)
            adapter.job_id = "000070"
            return value

    reviewer = VisionReviewer("k1se", adapter_factory=lambda: adapter, deliver=delivered.extend,
                              model="anthropic/claude-sonnet-5-5", backend=NewJobBackend(),
                              state_root=tmp_path / "state", clock=lambda: 1000.0)
    reviewer.run_once(archive(tmp_path))
    assert not any(event.kind == "vision_review_confirmed" for event in delivered)
    saved = json.loads((tmp_path / "state" / "k1se.json").read_text())
    result = json.loads(Path(saved["result"]).read_text())
    assert result["dispatch_status"] == "job_changed"


def append_frames(event: Event, stamps: tuple[float, float]) -> None:
    directory = Path(event.data["replay_dir"])
    with (directory / "meta.jsonl").open("a") as index:
        for stamp in stamps:
            frame = directory / f"{stamp}.raw.jpg"
            frame.write_bytes(f"fresh pixels {stamp}".encode())
            index.write(json.dumps({"evidence_version": 1, "printer": "k1se", "file": "part.gcode",
                                    "state": "printing", "frame": frame.name,
                                    "raw_sha256": hashlib.sha256(frame.read_bytes()).hexdigest(),
                                    "captured_at": stamp, "source_modified": stamp,
                                    "observed_job_id": "observed-1", "native_job_id": "00006F",
                                    "native_job_file": "part.gcode", "native_job_start": 900.0,
                                    "native_binding_error": None, "native_binding": native_binding(stamp)}) + "\n")


def test_budget_rearms_only_after_durable_clear_and_new_incident(tmp_path: Path) -> None:
    from printer_ops.vision_review import VisionReviewer

    adapter, delivered, backend = Adapter(), [], Backend("UNRESOLVED")
    clock = [1000.0]
    options = {"adapter_factory": lambda: adapter, "deliver": delivered.extend,
               "model": "anthropic/claude-sonnet-5-5", "backend": backend,
               "state_root": tmp_path / "state", "clock": lambda: clock[0]}
    reviewer = VisionReviewer("k1se", **options)
    event = archive(tmp_path)
    reviewer.run_once(event)
    for now in (1070.0, 1140.0, 1210.0):
        clock[0] = now
        append_frames(event, (now - 20, now - 10))
        reviewer.run_once(event)
    assert backend.calls == 3
    state_path = tmp_path / "state" / "k1se.json"
    saved = json.loads(state_path.read_text())
    assert saved["status"] == "exhausted" and saved["verdict"] == "UNRESOLVED"
    assert any(event.data.get("review_status") == "exhausted" for event in delivered)

    # Restart/new event key is not proof that the underlying detector cleared.
    restarted = VisionReviewer("k1se", **options)
    restarted.run_once(event)
    assert backend.calls == 3
    clock[0] = 1221.0
    clear_digest = hashlib.sha256(b"actually fresh clear detector frame").hexdigest()
    restarted._record_clear((1220.0, clear_digest, False))
    clock[0] = 1280.0
    append_frames(event, (1260.0, 1270.0))
    restarted.run_once(event)
    assert backend.calls == 4
    new_state = json.loads(state_path.read_text())
    assert new_state["attempts"] == 1 and new_state["incident_id"] != saved["incident_id"]
    # The same stored clear cannot repeatedly reset the next incident's budget.
    clock[0] = 1350.0
    append_frames(event, (1330.0, 1340.0))
    VisionReviewer("k1se", **options).run_once(event)
    assert backend.calls == 5
    assert json.loads(state_path.read_text())["attempts"] == 2


def test_parallel_owners_share_the_same_pending_claim(tmp_path: Path) -> None:
    from printer_ops.vision_review import VisionReviewer

    started, release = threading.Event(), threading.Event()

    class PendingBackend(Backend):
        def complete_images(self, *args: Any, **kwargs: Any) -> Any:
            started.set()
            assert release.wait(3)
            return super().complete_images(*args, **kwargs)

    backend, adapter = PendingBackend(), Adapter()
    options = {"adapter_factory": lambda: adapter, "deliver": lambda _events: None,
               "model": "anthropic/claude-sonnet-5-5", "backend": backend,
               "state_root": tmp_path / "state", "clock": lambda: 1000.0}
    first, second = VisionReviewer("k1se", **options), VisionReviewer("k1se", **options)
    event = archive(tmp_path)
    first.observe([event], state="printing", filename="part.gcode", observed_job_id="observed-1")
    assert started.wait(2)
    second.run_once(event)
    release.set()
    assert first.close(3)
    assert backend.calls == 1


@pytest.fixture(autouse=True)
def mocked_storage_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    """These unit tests check receipts and lifecycle; real storage flush is exercised by native replay."""
    monkeypatch.setattr("os.fsync", lambda _fd: None)
