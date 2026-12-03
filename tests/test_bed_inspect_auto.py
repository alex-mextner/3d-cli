from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bed_inspect_fakes import device
from printer_ops.watch import Event


def alarm(kind: str = "exception", **changes: Any) -> Event:
    data = {
        "file": "approved.gcode",
        "state": "paused",
        "exception": {"id": 532, "code": 1, "message": "detected dirty bed"},
    }
    data.update(changes)
    return Event("fixture", kind, "critical", "dirty bed", data, ts=200.0)


def test_only_native_dirty_bed_or_matching_pause_is_a_trigger() -> None:
    from printer_ops.bed_inspect_auto import is_dirty_pause_event

    assert is_dirty_pause_event(alarm())
    assert is_dirty_pause_event(
        alarm("state", reason="detected dirty bed", exception={})
    )
    assert not is_dirty_pause_event(alarm("bed_inspection"))
    assert not is_dirty_pause_event(alarm(exception={"id": 528, "code": 3}))
    assert not is_dirty_pause_event(
        alarm("state", state="printing", reason="detected dirty bed")
    )
    assert not is_dirty_pause_event(alarm(file=""))


def test_capture_uses_only_guarded_stationary_cli_and_keeps_origin(
    tmp_path: Path,
) -> None:
    from printer_ops.bed_inspect_auto import capture_pause

    calls = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        out = Path(argv[argv.index("--out") + 1])
        out.mkdir()
        (out / "report.json").write_text(
            json.dumps(
                {
                    "bed": "unknown",
                    "capture_complete": True,
                    "observations": [{"path": str(out / "frame-000.jpg")}],
                }
            )
        )
        return subprocess.CompletedProcess(argv, 1)

    result = capture_pause(
        device(),
        alarm(),
        tmp_path,
        runner=runner,
        argv_factory=lambda name, args: [
            "fixture-python",
            "bed_inspect.py",
            name,
            *args,
        ],
    )
    argv, kwargs = calls[0]
    assert (
        "--paused-file" in argv
        and argv[argv.index("--paused-file") + 1] == "approved.gcode"
    )
    assert not set(argv) & {"--yes", "--heights", "--part-height", "resume", "cancel"}
    assert kwargs["timeout"] <= 90
    assert result["automatic_action"] == "none" and result["bed"] == "unknown"
    assert (
        json.loads((tmp_path / "trigger.json").read_text())["data"]["file"]
        == "approved.gcode"
    )
    assert result["frames"] == 1


@pytest.mark.parametrize("failure", ["timeout", "exit", "missing"])
def test_failed_capture_is_reported_not_clearance(tmp_path: Path, failure: str) -> None:
    from printer_ops.bed_inspect_auto import capture_pause

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 90)
        return subprocess.CompletedProcess(argv, 2 if failure == "exit" else 1)

    result = capture_pause(
        device(),
        alarm(),
        tmp_path,
        runner=runner,
        argv_factory=lambda name, args: ["fixture", name, *args],
    )
    assert result["error"] and result["bed"] == "unknown"
    assert result["automatic_action"] == "none"


def test_sink_never_blocks_alerts_and_deduplicates_until_resume(tmp_path: Path) -> None:
    from printer_ops.bed_inspect_auto import PauseInspectionSink

    entered, release = threading.Event(), threading.Event()
    captures: list[Event] = []
    emitted: list[Event] = []

    def capture(dev: Any, event: Event, out: Path) -> dict[str, Any]:
        captures.append(event)
        entered.set()
        release.wait(2)
        return {
            "bed": "unknown",
            "automatic_action": "none",
            "frames": 3,
            "report": "report.json",
        }

    sink = PauseInspectionSink(device(), emitted.append, root=tmp_path, capture=capture)
    assert (
        sink.deliver([alarm()]) == []
    )  # diagnostic collection never claims to deliver an alert to the owner
    assert entered.wait(1)
    sink.deliver([alarm(), alarm("state", reason="detected dirty bed")])
    assert len(captures) == 1
    release.set()
    sink.close(3)
    assert len(emitted) == 1 and emitted[0].kind == "bed_inspection"
    sink.deliver([alarm()])
    assert len(captures) == 1
    sink.deliver([alarm("state", state="printing"), alarm()])
    sink.close(3)
    assert len(captures) == 2


def test_readonly_or_disabled_device_is_not_attached() -> None:
    from printer_ops.bed_inspect_auto import attach_inspector

    class Dispatcher:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, ...]] = []

        def add(self, *args: Any) -> None:
            self.calls.append(args)

        def submit(self, event: Event) -> None:
            raise AssertionError("no events at registration")

    dispatcher = Dispatcher()
    settings = {"min_severity": "warning", "dedup_s": 600}
    attach_inspector(dispatcher, device(), settings, dry_run=False)
    attach_inspector(
        dispatcher,
        replace(device(), access="read-only", watch={"bed": {"enabled": True}}),
        settings,
        dry_run=False,
    )
    assert not dispatcher.calls
    attach_inspector(
        dispatcher,
        replace(device(), watch={"bed": {"enabled": True}}),
        settings,
        dry_run=True,
    )
    assert not dispatcher.calls
    attach_inspector(
        dispatcher,
        replace(device(), watch={"bed": {"enabled": True}}),
        settings,
        dry_run=False,
    )
    assert len(dispatcher.calls) == 1


def test_watch_registers_inspection_before_network_alert_sinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from printer_ops import watch_run
    from printer_ops.watch_sinks import Dispatcher

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    dev = replace(
        device(),
        watch={"bed": {"enabled": True}, "tg_fallback": False, "agent_fallback": False},
    )
    settings = {dev.name: watch_run.settings_for(dev, {})}
    dispatcher = Dispatcher()
    watch_run.register_watch_routes(dispatcher, [dev], settings, dry_run=False)
    assert next(iter(dispatcher.routes)) == "bed-inspection:fixture"
    assert "stdout" in dispatcher.routes
    assert dispatcher.routes["bed-inspection:fixture"].sink.agent is False
