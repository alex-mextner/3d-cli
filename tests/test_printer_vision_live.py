"""The live `3d printer vision NAME` process, for real (#715): a subprocess against a loopback fake Moonraker.

What is proved: a print started from anywhere makes the poller load its scorer and release it after the grace
period while the process itself keeps polling; SIGTERM ends the loop with exit status 0 and ONE reason line; a
second live loop for the same printer is refused within seconds and names the holder; the lock dies with the
holder (SIGKILL); the one-shot `--once` is never blocked. The models are fakes (tests/vision_live_child.py)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from printer_fakes import FakeMoonraker, u1_status, write_devices

from printer_ops.vision_status import read_status

CHILD = Path(__file__).resolve().parent / "vision_live_child.py"
QUIET = ["--dry-run", "--no-verify", "--no-geometry", "--no-npu", "--no-keepalive"]  # a loopback fake has no wake-up socket
# SOI, APP0 (16-byte segment), SOS (8-byte header), scan data with a stuffed 0xFF, EOI: what the camera reader accepts
JPEG = b"\xff\xd8\xff\xe0\x00\x10" + b"\x00" * 14 + b"\xff\xda\x00\x08" + b"\x00" * 6 + b"\x12\x34\xff\x00\x56" * 8 + b"\xff\xd9"


class Live:
    """One running child: its stderr is a file the test reads."""

    def __init__(self, tmp_path: Path, name: str, argv: list[str], env: dict[str, str]) -> None:
        self.err_path = tmp_path / f"{name}.err"
        self.err = open(self.err_path, "w", encoding="utf-8")  # noqa: SIM115 — closed in end()
        self.proc = subprocess.Popen(
            [sys.executable, str(CHILD), *argv],
            stdout=subprocess.PIPE,
            stderr=self.err,
            env=env,
            text=True,
        )

    def stderr(self) -> str:
        return self.err_path.read_text(encoding="utf-8")

    def wait_for(self, condition: Callable[[], bool], what: str, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        if condition():
            return
        pytest.fail(f"timed out waiting for {what}; exit={self.proc.poll()}; stderr:\n{self.stderr()[-2000:]}")

    def end(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(timeout=10)
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        self.err.close()


@pytest.fixture
def world(tmp_path: Path) -> Iterator[tuple[FakeMoonraker, dict[str, str]]]:
    moon = FakeMoonraker(camera=JPEG)
    with moon.serve():
        write_devices(tmp_path / "config", moon)
        env = {
            **os.environ,
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "PYTHONUNBUFFERED": "1",
        }
        yield moon, env


def start(tmp_path: Path, env: dict[str, str], *extra: str, name: str = "live") -> Live:
    return Live(tmp_path, name, ["run", "u1", "--interval", "0.5", *QUIET, *extra], env)


def status_doc(tmp_path: Path) -> dict[str, Any]:
    return read_status("u1", tmp_path / "state" / "3d-cli" / "vision" / "u1.json") or {}


def set_state(moon: FakeMoonraker, state: str, filename: str = "") -> None:
    moon.status = u1_status(state, filename, 0.1 if state == "printing" else 0.0)


def test_a_print_loads_the_scorer_and_its_end_releases_it_while_the_poller_keeps_running(
    tmp_path: Path, world: tuple[FakeMoonraker, dict[str, str]]
) -> None:
    moon, env = world
    live = start(tmp_path, env, "--scorer-grace", "1.5")
    try:
        live.wait_for(lambda: status_doc(tmp_path).get("state") == "idle", "the first idle poll")
        assert status_doc(tmp_path)["scorer_loaded"] is False
        assert "scorer loaded" not in live.stderr()  # idle: no models, no frames
        set_state(moon, "printing", "benchy.gcode")  # started on the touchscreen: nobody called `3d printer start`
        live.wait_for(
            lambda: status_doc(tmp_path).get("scorer_loaded") is True and status_doc(tmp_path)["frames"] >= 1,
            "the scorer to load and a frame to be scored",
        )
        assert live.proc.poll() is None and moon.camera_hits >= 1
        set_state(moon, "complete", "benchy.gcode")
        live.wait_for(lambda: status_doc(tmp_path).get("scorer_loaded") is False, "the scorer to be released")
        assert live.proc.poll() is None  # the poller stays: the next print must be caught
        set_state(moon, "printing", "second.gcode")
        live.wait_for(lambda: status_doc(tmp_path).get("scorer_loaded") is True, "the second print to rebuild it")
        err = live.stderr()
        assert err.count("scorer loaded") == 2 and err.count("scorer released") == 1
        assert "state idle -> printing (benchy.gcode)" in err and "state printing -> complete" in err
    finally:
        live.end()


def test_sigterm_ends_the_loop_with_status_zero_and_one_reason_line(
    tmp_path: Path, world: tuple[FakeMoonraker, dict[str, str]]
) -> None:
    _, env = world
    live = start(tmp_path, env)
    try:
        live.wait_for(lambda: bool(status_doc(tmp_path)), "the loop to run")
        t0 = time.monotonic()
        live.proc.send_signal(signal.SIGTERM)
        assert live.proc.wait(timeout=5) == 0
        assert time.monotonic() - t0 < 5
    finally:
        live.end()
    reasons = [ln for ln in live.stderr().splitlines() if "exit reason=" in ln]
    assert len(reasons) == 1 and "reason=sigterm" in reasons[0] and reasons[0].startswith("u1: vision exit")


def test_sigterm_during_a_print_releases_the_scorer_before_the_exit_line(
    tmp_path: Path, world: tuple[FakeMoonraker, dict[str, str]]
) -> None:
    moon, env = world
    set_state(moon, "printing", "a.gcode")
    live = start(tmp_path, env)
    try:
        live.wait_for(lambda: status_doc(tmp_path).get("scorer_loaded") is True, "the scorer")
        live.proc.send_signal(signal.SIGTERM)
        assert live.proc.wait(timeout=5) == 0
    finally:
        live.end()
    lines = live.stderr().splitlines()
    released = next(i for i, ln in enumerate(lines) if "scorer released (process exit)" in ln)
    exited = next(i for i, ln in enumerate(lines) if "exit reason=sigterm" in ln)
    assert released < exited


def test_a_second_live_loop_for_the_same_printer_is_refused_and_names_the_holder(
    tmp_path: Path, world: tuple[FakeMoonraker, dict[str, str]]
) -> None:
    _, env = world
    first = start(tmp_path, env, name="first")
    try:
        first.wait_for(lambda: bool(status_doc(tmp_path)), "the first loop")
        t0 = time.monotonic()
        second = subprocess.run(
            [sys.executable, str(CHILD), "run", "u1", *QUIET],
            capture_output=True, text=True, env=env, timeout=20, check=False,
        )  # fmt: skip
        assert second.returncode != 0 and time.monotonic() - t0 < 10
        assert f"pid {first.proc.pid}" in second.stderr and "already running" in second.stderr
        assert first.proc.poll() is None  # the holder is untouched
    finally:
        first.end()


def test_the_lock_dies_with_the_holder_even_when_it_is_killed(
    tmp_path: Path, world: tuple[FakeMoonraker, dict[str, str]]
) -> None:
    _, env = world
    first = start(tmp_path, env, name="first")
    try:
        first.wait_for(lambda: bool(status_doc(tmp_path)), "the first loop")
    finally:
        first.end()  # SIGKILL: no handler, no cleanup
    second = start(tmp_path, env, name="second")
    try:
        second.wait_for(lambda: "vision started" in second.stderr(), "the second loop to take over the lock")
    finally:
        second.end()


def test_a_one_shot_look_is_not_blocked_by_a_running_loop(
    tmp_path: Path, world: tuple[FakeMoonraker, dict[str, str]]
) -> None:
    _, env = world
    first = start(tmp_path, env, name="first")
    try:
        first.wait_for(lambda: bool(status_doc(tmp_path)), "the loop")
        once = subprocess.run(
            [sys.executable, str(CHILD), "run", "u1", "--once", *QUIET],
            capture_output=True, text=True, env=env, timeout=30, check=False,
        )  # fmt: skip
        assert once.returncode == 0, once.stderr
        assert json.loads(once.stdout)["state"] == "idle"
    finally:
        first.end()
