"""Real `bin/3d` runs: nothing the agents or the monitors run can cancel a print (Refs #789).

The owner's order (2026-11-30): monitoring only pauses. The one cancel left is `3d printer cancel`, which needs
the owner's typed printer name and job file on top of `--yes`. Every run here talks to a loopback fake.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from printer_fakes import FakeMoonraker, u1_status, write_devices
from printer_fault_proxy import FaultProxy
from printer_macro_fakes import FakeMoonrakerMacros, write_fleet
from test_printer_vision_cycle import FILE, T0, Rig, Scores
from test_printer_vision_cycle import Clock as VisionClock

from printer_ops import jobwatch as J
from printer_ops import jobwatch_actions as A
from printer_ops.auto_pause import AutoPauser
from printer_ops.guard import PauseGuard
from printer_ops.moonraker import MoonrakerAdapter
from printer_ops.vision import Box, Frame, FrameScore
from printer_ops.watch import CRITICAL
from printer_ops.watch_sinks import Dispatcher, TgSink

from .workflow_helper import run_cli


def printing_u1(history_status: str = "in_progress") -> FakeMoonraker:
    """A printing U1 whose job history shows part.gcode as job 000042 with `history_status`."""
    moon = FakeMoonraker(status=u1_status("printing", "part.gcode", 0.3))
    moon.history = [
        {
            "job_id": "000042",
            "filename": "part.gcode",
            "status": history_status,
            "start_time": 1.0,
        }
    ]
    return moon


def test_the_job_watch_refuses_on_fail_cancel_and_touches_nothing(
    tmp_path: Path,
) -> None:
    """An agent asks the job watch to cancel: the option is refused with the way out, no request reaches the printer."""
    moon = printing_u1()
    with moon.serve():
        write_devices(tmp_path / "xdg-config", moon=moon)
        run = run_cli(
            tmp_path, "printer", "watch", "u1", "--job", "--yes", "--on-fail", "cancel"
        )
    assert run.returncode == 2, run.stdout + run.stderr
    assert "pause" in run.stderr and "3d printer cancel" in run.stderr
    assert moon.writes() == []


def test_a_bare_printer_cancel_with_yes_is_refused(tmp_path: Path) -> None:
    """`--yes` alone is not the owner's consent: the typed printer name and job file are required."""
    moon = printing_u1()
    with moon.serve():
        write_devices(tmp_path / "xdg-config", moon=moon)
        run = run_cli(tmp_path, "printer", "cancel", "u1", "--yes")
    assert run.returncode == 2, run.stdout + run.stderr
    assert (
        "--confirm-printer" in run.stderr
        and "--confirm-job" in run.stderr
        and "owner" in run.stderr
    )
    assert moon.writes() == []


def test_a_cancel_confirming_the_wrong_job_or_printer_is_refused(
    tmp_path: Path,
) -> None:
    """A cancel typed for another job file or another printer than the one running is refused and nothing is sent."""
    moon = printing_u1()
    with moon.serve():
        write_devices(tmp_path / "xdg-config", moon=moon)
        wrong_job = run_cli(
            tmp_path,
            "printer",
            "cancel",
            "u1",
            "--yes",
            "--confirm-printer",
            "u1",
            "--confirm-job",
            "other.gcode",
        )
        wrong_printer = run_cli(
            tmp_path,
            "printer",
            "cancel",
            "u1",
            "--yes",
            "--confirm-printer",
            "k1se",
            "--confirm-job",
            "part.gcode",
        )
    assert wrong_job.returncode == 1 and "part.gcode" in wrong_job.stderr, (
        wrong_job.stderr
    )
    assert wrong_printer.returncode == 1 and "k1se" in wrong_printer.stderr, (
        wrong_printer.stderr
    )
    assert moon.writes() == []


def test_the_owners_cancel_with_the_exact_printer_and_job_goes_through(
    tmp_path: Path,
) -> None:
    """The owner agreed in the conversation to cancel part.gcode on u1 and types the exact printer and job: it goes through."""
    moon = printing_u1()
    with moon.serve():
        write_devices(tmp_path / "xdg-config", moon=moon)
        run = run_cli(
            tmp_path,
            "printer",
            "cancel",
            "u1",
            "--yes",
            "--confirm-printer",
            "u1",
            "--confirm-job",
            "part.gcode",
        )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "cancel sent to u1 (job part.gcode)" in run.stdout
    assert [w.path for w in moon.writes()] == ["/printer/print/cancel"]


def test_a_cancel_the_history_cannot_confirm_is_refused_and_nothing_is_sent(
    tmp_path: Path,
) -> None:
    """The printer shows part.gcode printing but its history lists job 000042 as completed (the history lags, or the
    file was started again): the owner's typed names match the file, yet nothing is cancelled until the history agrees."""
    moon = printing_u1("completed")
    with moon.serve():
        write_devices(tmp_path / "xdg-config", moon=moon)
        run = run_cli(
            tmp_path, "printer", "cancel", "u1", "--yes",
            "--confirm-printer", "u1", "--confirm-job", "part.gcode",
        )  # fmt: skip
    assert run.returncode == 1, run.stdout + run.stderr
    assert "cannot confirm" in run.stderr and "000042" in run.stderr
    assert moon.writes() == []


def test_the_cancel_macro_is_not_a_way_around_it(tmp_path: Path) -> None:
    """`macro run CANCEL_PRINT --yes` (and its dry run) never reach the printer: a cancelling macro is the owner's
    `3d printer cancel`, nothing else."""
    u1 = FakeMoonrakerMacros(macros={"PAUSE": "p", "CANCEL_PRINT": "c"})
    u1.status = u1_status("printing", "part.gcode", 0.3)
    with u1.serve():
        env = {"THREED_FLEET": str(write_fleet(tmp_path, u1=u1))}
        real = run_cli(
            tmp_path,
            "printer",
            "-n",
            "u1",
            "macro",
            "run",
            "CANCEL_PRINT",
            "--yes",
            env_extra=env,
        )
        dry = run_cli(
            tmp_path,
            "printer",
            "-n",
            "u1",
            "macro",
            "run",
            "CANCEL_PRINT",
            "--yes",
            "--dry-run",
            env_extra=env,
        )
    assert (
        real.returncode == 1
        and "cancel" in real.stderr
        and "3d printer cancel" in real.stderr
    ), real.stderr
    assert dry.returncode == 1 and "cancel" in dry.stderr, dry.stderr
    assert u1.scripts == [] and u1.writes() == []


@pytest.mark.parametrize(
    "callback",
    ["MACRO=CANCEL_PRINT", "MACRO=N123CANCEL_PRINT", "MACRO=n7sdcard_reset_file"],
)
def test_a_macro_that_schedules_the_cancel_is_refused_too(
    tmp_path: Path, callback: str
) -> None:
    """`SET_PAUSE_NEXT_LAYER MACRO=CANCEL_PRINT` would run the cancel at the next layer (Klipper drops a line number
    before it): refused like the cancel."""
    u1 = FakeMoonrakerMacros(
        macros={"PAUSE": "p", "CANCEL_PRINT": "c", "SET_PAUSE_NEXT_LAYER": "s"}
    )
    u1.status = u1_status("printing", "part.gcode", 0.3)
    with u1.serve():
        env = {"THREED_FLEET": str(write_fleet(tmp_path, u1=u1))}
        run = run_cli(
            tmp_path,
            "printer",
            "-n",
            "u1",
            "macro",
            "run",
            "SET_PAUSE_NEXT_LAYER",
            "ENABLE=1",
            callback,
            "--yes",
            env_extra=env,
        )
    assert run.returncode == 1 and "cancel" in run.stderr, run.stdout + run.stderr
    assert u1.scripts == [] and u1.writes() == []


def test_the_owners_cancel_on_a_printer_with_history_is_bound_to_the_native_job(
    tmp_path: Path,
) -> None:
    """The owner's cancel on a printer that keeps a job history goes through for the job the history shows running."""
    moon = printing_u1()
    moon.history = [
        {
            "job_id": "000042",
            "filename": "part.gcode",
            "status": "in_progress",
            "start_time": 1.0,
        }
    ]
    with moon.serve():
        write_devices(tmp_path / "xdg-config", moon=moon)
        run = run_cli(
            tmp_path, "printer", "cancel", "u1", "--yes",
            "--confirm-printer", "u1", "--confirm-job", "part.gcode",
        )  # fmt: skip
    assert run.returncode == 0, run.stdout + run.stderr
    assert [w.path for w in moon.writes()] == ["/printer/print/cancel"]
    assert "/server/history/list" in [
        r.path for r in moon.requests
    ]  # the native job was read, not guessed


# ---- every monitor against a loopback Moonraker that records each request ------------------------------

CANCELLING = re.compile(r"cancel|CANCEL_PRINT|SDCARD_RESET_FILE", re.IGNORECASE)
JOB = "00006D"
START = T0


def printing_panel() -> FakeMoonraker:
    """A printing U1 whose history shows job 00006D of FILE in progress."""
    moon = FakeMoonraker(status=u1_status("printing", FILE, 0.3))
    moon.status["print_stats"]["total_duration"] = 100.0
    moon.history = [
        {
            "job_id": JOB,
            "filename": FILE,
            "status": "in_progress",
            "start_time": START - 100.0,
        }
    ]
    return moon


def assert_only_pauses(moon: FakeMoonraker, *, pauses: int) -> None:
    """What reached the printer: `pauses` POSTs to the pause endpoint, no other write, no cancel in any path or script."""
    assert [r.path for r in moon.requests if r.method == "POST"] == [
        "/printer/print/pause"
    ] * pauses
    seen = [r.path + "?" + str(r.query) for r in moon.requests] + moon.scripts
    assert [s for s in seen if CANCELLING.search(s)] == []
    assert moon.scripts == []


def responder(moon: FakeMoonraker | FaultProxy, tmp_path: Path) -> A.Responder:
    adapter = MoonrakerAdapter("u1", "127.0.0.1", moon.port)
    return A.Responder(
        adapter, A.bind(adapter), out_dir=tmp_path / "runs", tg_dry_run=True,
        sleep=lambda s: None, verify_s=0.0, echo=lambda s: None, evidence_fn=lambda p, j, d: "fake",
    )  # fmt: skip


LOST = J.Finding(J.PART_GONE, True, "the part is gone")


def test_the_job_watch_told_to_cancel_a_lost_print_only_pauses_it(
    tmp_path: Path,
) -> None:
    """The job watch finds the part gone and is asked to cancel: the printer receives one pause and no cancel."""
    moon = printing_panel()
    with moon.serve():
        out = responder(moon, tmp_path).respond(
            "cancel", [LOST], layer=20, files={}, extra={}
        )
    assert out.action == "pause" and [s.ok for s in out.steps if s.name == "pause"] == [
        True
    ]
    assert_only_pauses(moon, pauses=1)


def test_the_job_watch_whose_pause_is_refused_alerts_and_never_falls_back_to_a_cancel(
    tmp_path: Path,
) -> None:
    """The printer refuses the pause (HTTP 500): the owner is alerted with the failure; no cancel follows."""
    moon = printing_panel()
    with (
        moon.serve(),
        FaultProxy(moon.port, {"/printer/print/pause": 500}).serve() as wire,
    ):
        out = responder(wire, tmp_path).respond(
            "pause", [LOST], layer=20, files={}, extra={}
        )
    detail = [s.detail for s in out.steps if s.name == "pause"][0]
    assert "did not accept" in detail
    assert out.action == "pause" and [s.ok for s in out.steps if s.name == "pause"] == [
        False
    ]
    assert wire.writes() == [
        "/printer/print/pause"
    ]  # the one refused attempt; no fallback
    assert [r for r in wire.requests if CANCELLING.search(r[1] + r[2])] == []
    assert moon.writes() == [] and moon.scripts == []


def test_the_job_watch_leaves_a_new_native_job_of_the_same_file_alone(
    tmp_path: Path,
) -> None:
    """The watched job 00006D ended and the owner started the same file again (00006E): nothing is paused."""
    moon = printing_panel()
    with moon.serve():
        r = responder(moon, tmp_path)
        moon.history = [
            {
                "job_id": "00006E",
                "filename": FILE,
                "status": "in_progress",
                "start_time": START,
            }
        ]
        out = r.respond("pause", [LOST], layer=3, files={}, extra={})
    assert out.action == "alert"
    assert_only_pauses(moon, pauses=0)


def test_the_guard_pauses_a_verified_failure_through_the_wire_and_never_cancels(
    tmp_path: Path,
) -> None:
    """`printer guard` armed on job 00006D sees a verified failure on the camera: one pause goes out, nothing else."""
    moon = printing_panel()
    clock = VisionClock(START + 100.0)
    with moon.serve():
        guard = PauseGuard.arm(
            MoonrakerAdapter("u1", "127.0.0.1", moon.port), JOB, state_dir=tmp_path / "state",
            evidence_dir=tmp_path / "evidence", clock=clock, sleep=clock.advance,
        )  # fmt: skip
        result: dict[str, Any] = {}
        for n in range(60):
            clock.advance(5.0)
            frame = Frame(clock.now, f"frame-{n}".encode(), clock.now - 1)
            result = guard.observe(
                frame,
                FrameScore(3.31, [Box(0.1, 0.1, 0.9, 0.9, 3.31)], 128.0, [0.9], 2.168),
            )
            if result.get("terminal"):
                break
    assert result["outcome"] == "paused", result
    assert_only_pauses(moon, pauses=1)


def test_the_vision_loop_and_the_alert_chain_pause_a_spaghetti_print_and_never_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no agent to judge it, a verified spaghetti finding from the camera loop is paused by the watcher itself."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    moon = printing_panel()
    clock = VisionClock()
    sink = TgSink(
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "OK tg#1", ""),
        clock=clock,
    )
    dispatcher = Dispatcher(dedup_s=0, clock=clock)
    dispatcher.add("u1", [sink], CRITICAL)
    rig = Rig(
        tmp_path,
        score=Scores([0.0] * 10 + [3.0] * 40, verified=True),
        dispatcher=dispatcher,
        clock=clock,
    )
    with moon.serve():
        moon.history[0]["start_time"] = T0 - 100.0
        sink.attach(
            "u1",
            pauser=AutoPauser(
                "u1", adapter=lambda: MoonrakerAdapter("u1", "127.0.0.1", moon.port),
                claim_dir=tmp_path / "claims", clock=clock, sleep=clock.advance,
            ),
        )  # fmt: skip
        rig.print_file(0.3)
        for _ in range(60):
            rig.tick()
            if moon.writes():
                break
        for _ in range(
            20
        ):  # the failure goes on after the owner's resume: once per job, no second write
            rig.tick()
    assert (
        moon.status["print_stats"]["state"] == "paused"
    )  # the print the camera lost is paused, nothing more
    assert_only_pauses(moon, pauses=1)


def test_the_alert_chain_acts_only_on_a_job_it_can_bind_to_the_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The camera sees spaghetti but the printer's history shows no running job: the watcher touches nothing."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    moon = printing_panel()
    moon.history = []
    clock = VisionClock()
    dispatcher = Dispatcher(dedup_s=0, clock=clock)
    sink = TgSink(
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "OK tg#1", ""),
        clock=clock,
    )
    dispatcher.add("u1", [sink], CRITICAL)
    rig = Rig(
        tmp_path,
        score=Scores([3.0] * 40, verified=True),
        dispatcher=dispatcher,
        clock=clock,
    )
    with moon.serve():
        sink.attach(
            "u1",
            pauser=AutoPauser(
                "u1", adapter=lambda: MoonrakerAdapter("u1", "127.0.0.1", moon.port),
                claim_dir=tmp_path / "claims", clock=clock, sleep=clock.advance,
            ),
        )  # fmt: skip
        rig.print_file(0.3)
        for _ in range(40):
            rig.tick()
    assert (
        moon.status["print_stats"]["state"] == "printing"
    )  # no job bound to the history: left running, owner told
    assert_only_pauses(moon, pauses=0)
