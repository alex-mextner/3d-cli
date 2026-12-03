"""A detected empty path must block start and reach native pause without a notification sink."""
from __future__ import annotations

import copy
import io
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from commands import printer as printer_command
from printer_ops import preflight, watch_run
from printer_ops.auto_pause import AutoPauser, PauseResult
from printer_ops.base import Adapter, JobRecord, PrinterCommError, PrinterRefused, PrinterStatus
from printer_ops.devices import Device
from printer_ops.watch import CRITICAL, Event, MoonrakerDetector, moonraker_subscription
from printer_ops.watch_sinks import Dispatcher, StdoutSink, TgSink
from printer_fakes import FakeMoonraker, Recorded, write_devices
from printer_ops.moonraker import MoonrakerAdapter
from e2e.workflow_helper import run_cli

SENSOR = "filament_switch_sensor filament_sensor"
FILE = "gauges-0123456789abcdef.gcode"
START = 1_795_107_104.0
NOW = START + 12.0


@pytest.fixture(autouse=True)
def isolated_user_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR"):
        directory = tmp_path / key.lower()
        directory.mkdir(mode=0o700)
        monkeypatch.setenv(key, str(directory))
    monkeypatch.chdir(tmp_path)


def payload(detected: bool = False, state: str = "printing") -> dict[str, Any]:
    return {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": state, "filename": FILE, "filament_used": 1.0},
        "toolhead": {"extruder": "extruder", "homed_axes": "xyz"},
        "extruder": {"temperature": 220.0, "target": 220.0},
        SENSOR: {"filament_detected": detected, "enabled": True},
        "configfile": {"settings": {SENSOR: {"switch_pin": "!PC15", "pause_on_runout": True}}},
    }


def u1_payload(active: str = "extruder", empty: int = 1) -> dict[str, Any]:
    value = payload(True)
    del value[SENSOR]
    value["configfile"]["settings"] = {}
    value["toolhead"]["extruder"] = active
    for i in range(4):
        extruder = "extruder" if i == 0 else f"extruder{i}"
        name = f"filament_motion_sensor e{i}_filament"
        value[extruder] = {"temperature": 220.0, "target": 220.0}
        value[name] = {"filament_detected": i != empty, "enabled": True}
        value["configfile"]["settings"][name] = {
            "extruder": extruder, "analog_range": [0.0, 1504.0], "detection_length": 0.5,
        }
    value["filament_feed"] = {"left_filament": False, "right_filament": False}
    value["filament_detect"] = {"filament_detected": False}
    return value


def filament(events: list[Any]) -> list[Any]:
    return [event for event in events if event.kind == "filament"]


class SensorMoonraker(FakeMoonraker):
    """A query-aware loopback fake: misspelled object names return no sensor state."""

    def handler(self) -> type[BaseHTTPRequestHandler]:
        handler = super().handler()
        original = getattr(handler, "do_GET")
        fake = self

        def get(request: Any) -> None:
            url = urlsplit(request.path)
            params = parse_qs(url.query, keep_blank_values=True)
            if url.path == "/printer/objects/list":
                result = {"objects": [*fake.status, "configfile"]}
            elif url.path == "/printer/objects/query":
                objects = {**fake.status, "configfile": {"settings": fake.settings}}
                result = {"status": {name: objects[name] for name in params if name in objects}, "eventtime": 1.0}
            else:
                original(request)
                return
            fake.requests.append(Recorded("GET", url.path, params))
            request._reply({"result": result})

        setattr(handler, "do_GET", get)
        return handler


def test_initial_empty_snapshot_reports_current_job_once() -> None:
    detector = MoonrakerDetector("lab")
    events = filament(detector.on_status(payload(), NOW, full=True))
    assert len(events) == 1
    assert events[0].severity == CRITICAL
    assert events[0].data["file"] == FILE
    assert events[0].data["state"] == "printing"
    assert not filament(detector.on_status({}, NOW + 1))


def test_persistent_presence_absence_has_bounded_fresh_alarm() -> None:
    detector = MoonrakerDetector("lab")
    detector.on_status(payload(), NOW)
    assert not filament(detector.on_status({}, NOW + 29))
    assert len(filament(detector.on_status({}, NOW + 31))) == 1
    assert not filament(detector.on_status({}, NOW + 32))


def test_idle_empty_to_printing_without_sensor_edge_is_reported() -> None:
    detector = MoonrakerDetector("lab")
    assert not filament(detector.on_status(payload(state="standby"), NOW))
    events = filament(detector.on_status({"print_stats": {"state": "printing"}}, NOW + 1))
    assert len(events) == 1 and events[0].severity == CRITICAL


def test_recovery_new_runout_and_resume_without_recovery_rearm() -> None:
    detector = MoonrakerDetector("lab")
    detector.on_status(payload(), NOW)
    detector.on_status({SENSOR: {"filament_detected": True}}, NOW + 1)
    assert len(filament(detector.on_status({SENSOR: {"filament_detected": False}}, NOW + 2))) == 1
    detector.on_status({"print_stats": {"state": "paused"}}, NOW + 3)
    events = filament(detector.on_status({"print_stats": {"state": "printing"}}, NOW + 4))
    assert len(events) == 1 and events[0].severity == CRITICAL


def test_u1_inactive_head_does_not_alarm_but_switching_to_empty_head_does() -> None:
    detector = MoonrakerDetector("lab")
    assert not filament(detector.on_status(u1_payload(), NOW))
    events = filament(detector.on_status({"toolhead": {"extruder": "extruder1"}}, NOW + 1))
    assert len(events) == 1
    assert events[0].data["sensor"] == "filament_motion_sensor e1_filament"


def test_unknown_active_head_is_unverified_not_empty_or_healthy() -> None:
    value = u1_payload()
    del value["toolhead"]["extruder"]
    events = MoonrakerDetector("lab").on_status(value, NOW)
    assert not filament(events)
    assert any(event.kind == "filament_unverified" for event in events)


def test_real_encoder_initial_false_is_not_physical_absence() -> None:
    value = payload()
    del value[SENSOR]
    name = "filament_motion_sensor encoder"
    value[name] = {"filament_detected": False, "enabled": True}
    value["configfile"]["settings"] = {name: {"extruder": "extruder", "detection_length": 7.0}}
    assert not filament(MoonrakerDetector("lab").on_status(value, NOW))


def test_real_encoder_later_motion_stop_is_still_reported() -> None:
    name = "filament_motion_sensor encoder"
    value = payload()
    del value[SENSOR]
    value[name] = {"filament_detected": False, "enabled": True}
    value["configfile"]["settings"] = {name: {"extruder": "extruder", "detection_length": 7.0}}
    detector = MoonrakerDetector("lab")
    detector.on_status(value, NOW)
    detector.on_status({name: {"filament_detected": True}}, NOW + 1)
    events = filament(detector.on_status({name: {"filament_detected": False}}, NOW + 2))
    assert len(events) == 1 and events[0].severity == CRITICAL
    assert events[0].data["presence"] is False


def test_enabling_already_empty_presence_sensor_is_reported() -> None:
    value = payload()
    value[SENSOR]["enabled"] = False
    detector = MoonrakerDetector("lab")
    first = detector.on_status(value, NOW)
    assert not filament(first)
    assert any(event.kind == "filament_unverified" for event in first)
    assert len(filament(detector.on_status({SENSOR: {"enabled": True}}, NOW + 1))) == 1


def test_live_adapter_discovers_and_reads_physical_sensor_configuration() -> None:
    value = payload(state="standby")
    settings = value.pop("configfile")["settings"]
    fake = SensorMoonraker(status=value, settings=settings)
    with fake.serve():
        adapter = MoonrakerAdapter("lab", "127.0.0.1", fake.port)
        result = adapter.filament_status()
    assert result[SENSOR] == {"filament_detected": False, "enabled": True}
    assert result["configfile"]["settings"][SENSOR]["pause_on_runout"] is True
    assert not fake.writes()


def test_subscription_carries_active_extruder_and_sensor_configuration() -> None:
    sub = moonraker_subscription(["toolhead", "configfile", SENSOR])
    assert "extruder" in (sub["toolhead"] or [])
    assert "settings" in (sub["configfile"] or [])


class Printer(Adapter):
    kind = "moonraker"

    def __init__(self, raw: dict[str, Any]) -> None:
        super().__init__("lab", "127.0.0.1", 1)
        self.raw = raw
        self.pauses = 0
        self.starts = 0
        self.fail_reads = 0

    def status(self) -> PrinterStatus:
        state = self.raw["print_stats"]["state"]
        return PrinterStatus("idle" if state == "standby" else state, state, filename=FILE, raw=self.raw)

    def filament_status(self) -> dict[str, Any]:
        if self.fail_reads:
            self.fail_reads -= 1
            raise PrinterCommError("temporary sensor read failure")
        return copy.deepcopy(self.raw)

    def history(self, limit: int) -> list[JobRecord]:
        return [JobRecord(FILE, "in_progress", START, 12.0, 0.0, "000074")]

    def pause(self) -> None:
        self.pauses += 1
        self.raw["print_stats"]["state"] = "paused"

    def start(self, remote_name: str) -> None:
        self.starts += 1
        self.raw["print_stats"]["state"] = "printing"


def test_empty_path_refuses_native_start() -> None:
    printer = Printer(payload(state="standby"))
    with pytest.raises(PrinterRefused, match="filament"):
        printer_command._start_and_report(printer, "lab", FILE)
    assert printer.starts == 0


def test_last_start_check_uses_requested_tools() -> None:
    value = u1_payload()
    value["print_stats"]["state"] = "standby"
    printer = Printer(value)
    with pytest.raises(PrinterRefused, match="e1_filament"):
        printer_command._start_and_report(printer, "lab", FILE, used_tools=[1])
    assert printer.starts == 0


def test_quiet_explicit_policy_is_not_disabled(tmp_path: Path) -> None:
    device = Device("lab", "moonraker", "127.0.0.1", 1, None, tmp_path / "devices.yaml",
                    watch={"pause_without_agent": "critical-only", "tg_fallback": False,
                           "agent_fallback": False})
    assert watch_run.settings_for(device, {})["pause_policy"] == "critical-only"


def test_initial_absence_reaches_native_pause_without_telegram_or_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    printer = Printer(payload())
    pauser = AutoPauser("lab", adapter=lambda: printer, claim_dir=tmp_path / "claims", clock=lambda: NOW)
    monkeypatch.setattr("printer_ops.auto_pause.AutoPauser", lambda name: pauser)
    settings = {"sinks": {"stdout": False, "tg_fallback": False, "exec": [], "steer": []},
                "pause_policy": "critical-only", "agent_fallback": False,
                "min_severity": "info", "dedup_s": 600.0}
    dispatcher = Dispatcher(clock=lambda: NOW)
    dispatcher.add_settings("lab", settings)
    detector = MoonrakerDetector("lab")
    dispatcher.process(detector.on_status(printer.raw, NOW, full=True))
    assert printer.pauses == 1 and printer.status().state == "paused"
    records = [json.loads(path.read_text()) for path in (tmp_path / "claims").rglob("*.json")]
    claim = next(record for record in records if record.get("outcome") == "paused")
    assert claim["outcome"] == "paused" and claim["filename"] == FILE
    dispatcher.process(detector.on_status({}, NOW + 1))
    assert printer.pauses == 1
    assert "tg" not in dispatcher.routes


def test_known_unsent_sensor_read_failure_can_retry_on_fresh_alarm(tmp_path: Path) -> None:
    clock = [NOW]
    printer = Printer(payload())
    printer.fail_reads = 1
    pauser = AutoPauser("lab", adapter=lambda: printer, claim_dir=tmp_path / "claims", clock=lambda: clock[0])
    dispatcher = Dispatcher(clock=lambda: clock[0])
    dispatcher.pausers["lab"] = pauser
    dispatcher.add("lab", [], min_severity="warning", dedup_s=600)
    detector = MoonrakerDetector("lab")
    dispatcher.process(detector.on_status(payload(), NOW))
    assert dispatcher.last_event["lab"]["data"]["outcome"] == "failed" and printer.pauses == 0
    assert not list((tmp_path / "claims").glob("*.json"))
    clock[0] = NOW + 31
    dispatcher.process(detector.on_status({}, clock[0]))
    assert dispatcher.last_event["lab"]["data"]["outcome"] == "paused" and printer.pauses == 1


def test_reload_and_resume_rearm_a_new_episode_across_watcher_restart(tmp_path: Path) -> None:
    clock = [NOW]
    printer = Printer(payload())
    claims = tmp_path / "claims"
    pauser = AutoPauser("lab", adapter=lambda: printer, claim_dir=claims, clock=lambda: clock[0])
    dispatcher = Dispatcher(clock=lambda: clock[0])
    dispatcher.pausers["lab"] = pauser
    dispatcher.add("lab", [], min_severity="critical", dedup_s=600)
    detector = MoonrakerDetector("lab")
    dispatcher.process(detector.on_status(printer.raw, NOW))
    assert dispatcher.last_event["lab"]["data"]["outcome"] == "paused"
    clock[0] += 1
    printer.raw[SENSOR]["filament_detected"] = True
    dispatcher.process(detector.on_status(printer.raw, clock[0], full=True))
    clock[0] += 1
    printer.raw[SENSOR]["filament_detected"] = False
    printer.raw["print_stats"]["state"] = "printing"
    restarted = AutoPauser("lab", adapter=lambda: printer, claim_dir=claims, clock=lambda: clock[0])
    dispatcher.pausers["lab"] = restarted
    dispatcher.process(MoonrakerDetector("lab").on_status(printer.raw, clock[0], full=True))
    assert dispatcher.last_event["lab"]["data"]["outcome"] == "paused"
    assert printer.pauses == 2
    records = [json.loads(path.read_text()) for path in claims.rglob("*.json")]
    assert sum(record.get("outcome") == "paused" for record in records) == 2


def test_resume_without_verified_reload_cannot_duplicate_native_pause(tmp_path: Path) -> None:
    clock = [NOW]
    printer = Printer(payload())
    pauser = AutoPauser("lab", adapter=lambda: printer, claim_dir=tmp_path, clock=lambda: clock[0])
    first = pauser.pause(MoonrakerDetector("lab").on_status(printer.raw, NOW))
    assert first is not None and first.outcome == "paused"
    clock[0] += 31
    printer.raw["print_stats"]["state"] = "printing"
    second = pauser.pause(MoonrakerDetector("lab").on_status(printer.raw, clock[0]))
    assert second is not None and second.outcome == "skipped"
    assert printer.pauses == 1


@pytest.mark.parametrize("lost_reply", [False, True])
def test_unknown_pause_send_never_rearms_even_after_present(tmp_path: Path, lost_reply: bool) -> None:
    class UnverifiedPrinter(Printer):
        def pause(self) -> None:
            self.pauses += 1
            if lost_reply:
                raise PrinterCommError("lost native reply")

    clock = [NOW]
    printer = UnverifiedPrinter(payload())
    pauser = AutoPauser("lab", adapter=lambda: printer, claim_dir=tmp_path, clock=lambda: clock[0], verify_s=0)
    detector = MoonrakerDetector("lab")
    first = pauser.pause(detector.on_status(printer.raw, NOW))
    assert first is not None and first.outcome in ("failed", "pause_unverified")
    clock[0] += 1
    printer.raw[SENSOR]["filament_detected"] = True
    pauser.pause(detector.on_status(printer.raw, clock[0], full=True))
    clock[0] += 1
    printer.raw[SENSOR]["filament_detected"] = False
    second = pauser.pause(detector.on_status(printer.raw, clock[0], full=True))
    assert second is not None and second.outcome == "skipped"
    assert printer.pauses == 1


def test_two_concurrent_watchers_send_only_one_native_pause(tmp_path: Path) -> None:
    barrier = threading.Barrier(2)

    class ConcurrentPrinter(Printer):
        def history(self, limit: int) -> list[JobRecord]:
            barrier.wait(timeout=3)
            return super().history(limit)

    printer = ConcurrentPrinter(payload())
    events = MoonrakerDetector("lab").on_status(printer.raw, NOW)

    def attempt(_: int) -> Any:
        return AutoPauser("lab", adapter=lambda: printer, claim_dir=tmp_path, clock=lambda: NOW).pause(events)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, [0, 1]))
    assert sorted(result.outcome for result in results) == ["paused", "skipped"]
    assert printer.pauses == 1


@pytest.mark.parametrize("recovery", ["filament", "tool", "file"])
def test_stale_sensor_event_never_pauses_a_changed_path_or_job(tmp_path: Path, recovery: str) -> None:
    raw = u1_payload(active="extruder1")
    event = filament(MoonrakerDetector("lab").on_status(raw, NOW))[0]
    printer = Printer(raw)
    if recovery == "filament":
        raw["filament_motion_sensor e1_filament"]["filament_detected"] = True
    elif recovery == "tool":
        raw["toolhead"]["extruder"] = "extruder"
    else:
        event.data["file"] = "earlier-job.gcode"
    result = AutoPauser("lab", adapter=lambda: printer, claim_dir=tmp_path, clock=lambda: NOW).pause([event])
    assert result is not None and result.outcome == "skipped"
    assert printer.pauses == 0


@pytest.mark.parametrize("disabled", [False, True])
def test_preflight_reports_absent_or_disabled_presence_sensor(tmp_path: Path, disabled: bool) -> None:
    path = tmp_path / "part.gcode"
    path.write_text("G90\nM83\nG1 X10 Y10 E1\n; filament used [mm] = 1\n")
    value = payload()
    value[SENSOR]["enabled"] = not disabled
    report = preflight.run_preflight(path, status=PrinterStatus("idle", "standby", raw=value))
    checks = [check for check in report.checks if check.name.startswith("filament sensor")]
    assert checks and any(check.status == preflight.FAIL for check in checks)


def test_preflight_checks_used_head_not_idle_active_head(tmp_path: Path) -> None:
    path = tmp_path / "part.gcode"
    path.write_text("G90\nM83\nG1 X10 Y10 E1\n; filament used [mm] = 0, 1, 0, 0\n")
    report = preflight.run_preflight(path, status=PrinterStatus("idle", "standby", raw=u1_payload()))
    checks = [check for check in report.checks if check.name.startswith("filament sensor")]
    assert any(check.status == preflight.FAIL and "e1_filament" in check.detail for check in checks)


def test_preflight_ignores_unused_empty_head_and_manual_feed_metadata(tmp_path: Path) -> None:
    path = tmp_path / "part.gcode"
    path.write_text("G90\nM83\nG1 X10 Y10 E1\n; filament used [mm] = 1, 0, 0, 0\n")
    report = preflight.run_preflight(path, status=PrinterStatus("idle", "standby", raw=u1_payload()))
    checks = [check for check in report.checks if check.name.startswith("filament sensor")]
    assert len(checks) == 1 and checks[0].status == preflight.PASS


def test_actual_object_case_is_preserved_and_settings_are_case_insensitive() -> None:
    from printer_ops.filament_sensors import check_filament, sensors

    value = payload(True)
    name = "filament_switch_sensor Runout"
    value[name] = value.pop(SENSOR)
    settings = {name.lower(): value.pop("configfile")["settings"][SENSOR]}
    fake = SensorMoonraker(status=value, settings=settings)
    with fake.serve():
        result = MoonrakerAdapter("lab", "127.0.0.1", fake.port).filament_status()
    assert result[name]["filament_detected"] is True
    assert [sensor.name for sensor in sensors(result)] == [name]
    assert [outcome for _, outcome, _ in check_filament(result, [0])] == ["PASS"]


def test_jobwatch_preserves_active_extruder_subscription() -> None:
    from printer_ops.jobwatch_sources import query_string

    fields = parse_qs(query_string(["toolhead", "configfile", SENSOR]))["toolhead"][0].split(",")
    assert {"position", "homed_axes", "extruder"} <= set(fields)


def test_unused_initial_head_is_unverified_until_extrusion_starts() -> None:
    value = u1_payload(empty=0)
    value["print_stats"]["filament_used"] = 0.0
    detector = MoonrakerDetector("lab")
    first = detector.on_status(value, NOW)
    assert not filament(first)
    assert any(event.kind == "filament_unverified" for event in first)
    assert not filament(detector.on_status({"toolhead": {"extruder": "extruder1"}}, NOW + 1))
    assert not filament(detector.on_status({"print_stats": {"filament_used": 0.5}}, NOW + 2))
    events = filament(detector.on_status({"toolhead": {"extruder": "extruder"}}, NOW + 3))
    assert len(events) == 1


def test_unmapped_switch_on_multiple_heads_is_unverified_not_a_global_empty_path() -> None:
    from printer_ops.filament_sensors import check_filament

    value = payload()
    value["extruder1"] = {"temperature": 25.0, "target": 0.0}
    events = MoonrakerDetector("lab").on_status(value, NOW)
    assert not filament(events)
    assert any(event.kind == "filament_unverified" for event in events)
    checks = check_filament(value, [0])
    assert checks and all(status == "SKIP" for _, status, _ in checks)
    assert any("association" in detail for _, _, detail in checks)


def test_fresh_absence_reminder_keeps_notification_dedup_key() -> None:
    detector = MoonrakerDetector("lab")
    first = filament(detector.on_status(payload(), NOW))[0]
    reminder = filament(detector.on_status({}, NOW + 31))[0]
    assert first.key == reminder.key and reminder.ts > first.ts


def test_ordinary_present_reading_does_not_query_printer_or_create_claim_state(tmp_path: Path) -> None:
    calls = []

    def unexpected_adapter() -> Adapter:
        calls.append(True)
        raise AssertionError("no paused filament episode exists")

    pauser = AutoPauser("lab", adapter=unexpected_adapter, claim_dir=tmp_path / "claims", clock=lambda: NOW)
    pauser.pause(MoonrakerDetector("lab").on_status(payload(True), NOW))
    assert not calls
    assert not (tmp_path / "claims").exists()


def test_failed_recovery_read_retries_on_fresh_present_observation(tmp_path: Path) -> None:
    clock = [NOW]
    printer = Printer(payload())
    pauser = AutoPauser("lab", adapter=lambda: printer, claim_dir=tmp_path / "claims", clock=lambda: clock[0])
    dispatcher = Dispatcher(clock=lambda: clock[0])
    dispatcher.pausers["lab"] = pauser
    dispatcher.add("lab", [], min_severity="critical", dedup_s=600)
    detector = MoonrakerDetector("lab")
    dispatcher.process(detector.on_status(printer.raw, clock[0]))
    assert printer.pauses == 1
    clock[0] += 1
    printer.raw[SENSOR]["filament_detected"] = True
    printer.fail_reads = 1
    dispatcher.process(detector.on_status(printer.raw, clock[0], full=True))
    clock[0] += 31
    dispatcher.process(detector.on_status({}, clock[0]))
    clock[0] += 1
    printer.raw[SENSOR]["filament_detected"] = False
    printer.raw["print_stats"]["state"] = "printing"
    dispatcher.process(detector.on_status(printer.raw, clock[0], full=True))
    assert printer.pauses == 2


def test_camera_event_keeps_existing_agent_first_policy() -> None:
    calls = []

    class Pauser:
        def pause(self, events: list[Event]) -> None:
            calls.extend(events)

    dispatcher = Dispatcher(clock=lambda: NOW)
    dispatcher.pausers["lab"] = Pauser()
    event = Event("lab", "vision_part_detached", CRITICAL, "detached", {"confidence": "high"}, ts=NOW)
    dispatcher.process([event])
    assert not calls


def test_skipped_native_attempt_stays_local_and_respects_notification_floor() -> None:
    class Pauser:
        def pause(self, events: list[Event]) -> PauseResult:
            return PauseResult("lab", "skipped", "already claimed", "000074", FILE, events[0], None)

    output = io.StringIO()
    dispatcher = Dispatcher(clock=lambda: NOW)
    dispatcher.pausers["lab"] = Pauser()
    dispatcher.add("lab", [StdoutSink(output)], min_severity="critical", dedup_s=600)
    event = filament(MoonrakerDetector("lab").on_status(payload(), NOW))[0]
    dispatcher.process([event])
    dispatcher.process([event])
    sent = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [item["kind"] for item in sent] == ["filament"]
    assert dispatcher.last_event["lab"]["data"]["outcome"] == "skipped"


def test_unexpected_pauser_failure_remains_a_visible_local_outcome() -> None:
    class Pauser:
        def pause(self, events: list[Event]) -> None:
            raise RuntimeError("unexpected failure")

    dispatcher = Dispatcher(clock=lambda: NOW)
    dispatcher.pausers["lab"] = Pauser()
    dispatcher.process(MoonrakerDetector("lab").on_status(payload(), NOW))
    result = dispatcher.last_event["lab"]
    assert result["kind"] == "auto_pause" and result["data"]["outcome"] == "failed"


def test_telegram_renders_existing_physical_pause_receipt_without_pausing_again() -> None:
    sent = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sent.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, "", "")

    event = filament(MoonrakerDetector("lab").on_status(payload(), NOW))[0]
    receipt = PauseResult("lab", "paused", "verified", "000074", FILE, event, None, "http://127.0.0.1")
    sink = TgSink(runner=runner, clock=lambda: NOW)
    sink.deliver([event, receipt.to_event()])
    assert len(sent) == 1
    assert "PAUSED" in sent[0] and "Resume" in sent[0] and "http://127.0.0.1" in sent[0]


@pytest.mark.parametrize("changed", [False, True])
def test_force_approval_covers_only_the_exact_observed_filament_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool,
) -> None:
    from printer_ops.filament_sensors import check_filament

    printer = Printer(payload(state="standby"))
    printer.raw[SENSOR]["enabled"] = False
    report = preflight.Report(FILE, [preflight.Check(*row) for row in check_filament(printer.raw, [0])])
    monkeypatch.setattr("printer_ops.force_hatch.require_force_approval", lambda **kwargs: "fake-owner-approval")
    approved = printer_command._require_preflight_pass(report, "lab", tmp_path / FILE, "abc", FILE, {"--force": ""})
    if changed:
        printer.raw[SENSOR]["enabled"] = True
        with pytest.raises(PrinterRefused, match="filament"):
            printer_command._start_and_report(printer, "lab", FILE, approved_filament_failures=approved)
        assert printer.starts == 0
    else:
        printer_command._start_and_report(printer, "lab", FILE, approved_filament_failures=approved)
        assert printer.starts == 1


@pytest.mark.parametrize("disabled", [False, True])
def test_cli_preflight_and_start_refuse_known_empty_or_disabled_sensor(tmp_path: Path, disabled: bool) -> None:
    value = payload(state="standby")
    value[SENSOR]["enabled"] = not disabled
    settings = value.pop("configfile")["settings"]
    fake = SensorMoonraker(status=value, settings=settings)
    (tmp_path / "part.gcode").write_text("G90\nM83\nG1 X10 Y10 E1\n; filament used [mm] = 1\n")
    with fake.serve():
        write_devices(tmp_path / "xdg-config", moon=fake)
        checked = run_cli(tmp_path, "print-preflight", "part.gcode", "--printer", "u1", "--json")
        uploaded = run_cli(tmp_path, "printer", "upload", "u1", "part.gcode")
        started = run_cli(tmp_path, "printer", "start", "u1", "part.gcode", "--yes")
    assert checked.returncode == 1, checked.stdout + checked.stderr
    checks = json.loads(checked.stdout)["checks"]
    assert any(row["name"].startswith("filament sensor") and row["status"] == "FAIL" for row in checks)
    assert uploaded.returncode == 0, uploaded.stdout + uploaded.stderr
    assert started.returncode == 1 and "preflight FAIL; start refused" in started.stderr
    assert "filament sensor" in started.stdout
    assert "/printer/print/start" not in [request.path for request in fake.writes()]
