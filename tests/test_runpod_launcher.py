"""The project gate must use a real remote runner without losing failures or evidence."""
from __future__ import annotations

import importlib.util
import io
import os
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    path = ROOT / "scripts" / "test_runpod.py"
    assert path.is_file(), "the test gate needs its RunPod launcher"
    spec = importlib.util.spec_from_file_location("project_test_runpod", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "LOG_DIR", tmp_path)
    return module


class Runner:
    def __init__(self, code: int) -> None:
        self.stdout = io.StringIO("remote gate starts\nremote gate finishes\n")
        self.code = code
        self.pid = 424242
        self.direct_signals: list[int] = []

    def __enter__(self) -> Runner:
        return self

    def __exit__(self, *_args: object) -> None:
        pass

    def wait(self) -> int:
        return self.code

    def send_signal(self, signum: int) -> None:
        self.direct_signals.append(signum)


@pytest.mark.parametrize(("remote_code", "expected"), [(0, 0), (7, 7), (21, 21), (124, 124), (-15, 143)])
def test_full_remote_gate_preserves_args_status_and_private_log(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], remote_code: int, expected: int,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def start(cmd: list[str], **kwargs: Any) -> Runner:
        calls.append((cmd, kwargs))
        return Runner(remote_code)

    monkeypatch.setattr(launcher.subprocess, "Popen", start)
    monkeypatch.setenv("CI", "1")  # An ambient variable cannot enable local heavy tests.
    monkeypatch.chdir(tmp_path)
    rc = launcher.main([
        "env", "UV_PROJECT_ENVIRONMENT=.venv", "uv", "run",
        "python", "tests/run_gate.py", "--fast", "-k", "registry or errors",
    ])

    assert rc == expected
    assert len(calls) == 1
    cmd, options = calls[0]
    assert cmd[0] == "runpod-run"
    assert cmd[cmd.index("--") + 1:] == [
        "env", "UV_PROJECT_ENVIRONMENT=.venv", "uv", "run",
        "python", "tests/run_gate.py", "-k", "registry or errors",
    ]
    assert options["cwd"] == ROOT
    assert "env" not in options  # No invented CI/RunPod marker is passed to the child.
    logs = list(tmp_path.glob("test-runpod-*.log"))
    assert len(logs) == 1
    assert logs[0].stat().st_mode & 0o777 == 0o600
    saved = logs[0].read_text()
    assert "remote gate starts" in saved and "remote gate finishes" in saved
    assert f"exit={expected}" in saved and "elapsed=" in saved
    assert "full remote gate" in saved
    output = capsys.readouterr()
    assert "remote gate finishes" in output.out
    assert output.err.count(str(logs[0])) == 2


def test_missing_runner_fails_closed_and_logs_before_launch(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def missing(*_args: Any, **_kwargs: Any) -> None:
        logs = list(tmp_path.glob("test-runpod-*.log"))
        assert len(logs) == 1 and "start" in logs[0].read_text()
        raise FileNotFoundError(2, os.strerror(2), "runpod-run")

    monkeypatch.setattr(launcher.subprocess, "Popen", missing)
    assert launcher.main(["python", "tests/run_gate.py"]) == 127
    logs = list(tmp_path.glob("test-runpod-*.log"))
    saved = logs[0].read_text()
    assert "FileNotFoundError" in saved and "exit=127" in saved
    assert capsys.readouterr().err.count(str(logs[0])) == 2


def test_missing_command_never_starts_a_remote_job(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("an empty command must not allocate a pod")

    monkeypatch.setattr(launcher.subprocess, "Popen", forbidden)
    assert launcher.main(["--fast"]) == 2
    assert "exit=2" in next(tmp_path.glob("test-runpod-*.log")).read_text()


def test_each_attempt_keeps_a_distinct_log(
    launcher: ModuleType, tmp_path: Path,
) -> None:
    assert launcher.main([]) == 2
    assert launcher.main([]) == 2
    assert len(list(tmp_path.glob("test-runpod-*.log"))) == 2


def _request_signal(launcher: ModuleType, signum: int) -> None:
    handler = launcher.signal.getsignal(signum)
    assert callable(handler), "parent cancellation needs a temporary forwarding handler"
    handler(signum, None)


def test_cancellation_is_forwarded_once_and_cleanup_output_is_drained(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    signals: list[tuple[int, int]] = []
    options: dict[str, Any] = {}
    runner = Runner(130)
    drained: list[str] = []

    def output() -> Any:
        _request_signal(launcher, launcher.signal.SIGINT)
        _request_signal(launcher, launcher.signal.SIGINT)
        _request_signal(launcher, launcher.signal.SIGTERM)
        yield "cleanup finished\n"
        drained.append("finished")

    runner.stdout = output()
    original = launcher.signal.getsignal(launcher.signal.SIGINT)

    def start(_command: list[str], **kwargs: Any) -> Runner:
        options.update(kwargs)
        return runner

    monkeypatch.setattr(launcher.subprocess, "Popen", start)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    assert launcher.main(["python", "tests/run_gate.py"]) == 130
    assert options.get("start_new_session") is True
    assert signals == [(runner.pid, launcher.signal.SIGINT)]
    assert drained == ["finished"]
    assert launcher.signal.getsignal(launcher.signal.SIGINT) is original
    saved = next(tmp_path.glob("test-runpod-*.log")).read_text()
    assert "cleanup finished" in saved and "exit=130" in saved


def test_termination_during_wait_still_reaches_the_runner_once(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[tuple[int, int]] = []
    runner = Runner(130)

    def wait() -> int:
        _request_signal(launcher, launcher.signal.SIGTERM)
        _request_signal(launcher, launcher.signal.SIGTERM)
        return 130

    monkeypatch.setattr(runner, "wait", wait)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_kw: runner)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    assert launcher.main(["python", "tests/run_gate.py"]) == 130
    assert signals == [(runner.pid, launcher.signal.SIGTERM)]


class BrokenOutput:
    def write(self, _text: str) -> None:
        raise BrokenPipeError("terminal closed")

    def flush(self) -> None:
        pass


def test_terminal_failure_cancels_then_drains_without_blocking_child_output(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    signals: list[tuple[int, int]] = []
    runner = Runner(0)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_kw: runner)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    with monkeypatch.context() as local:
        local.setattr(launcher.sys, "stdout", BrokenOutput())
        assert launcher.main(["python", "tests/run_gate.py"]) != 0
    assert signals == [(runner.pid, launcher.signal.SIGINT)]
    assert runner.stdout.read() == ""
    saved = next(tmp_path.glob("test-runpod-*.log")).read_text()
    assert "remote gate finishes" in saved and "complete" in saved


def test_log_failure_cancels_then_drains_without_blocking_child_output(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    signals: list[tuple[int, int]] = []
    runner = Runner(0)
    real_open = launcher.os.fdopen

    class FailingLog:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.file = real_open(*args, **kwargs)
            self.writes = 0

        def __enter__(self) -> FailingLog:
            return self

        def __exit__(self, *_args: Any) -> None:
            self.close()

        def close(self) -> None:
            self.file.close()

        def write(self, text: str) -> Any:
            self.writes += 1
            if self.writes > 1:
                raise OSError(28, "No space left on device")
            return self.file.write(text)

        def flush(self) -> None:
            self.file.flush()

    monkeypatch.setattr(launcher.os, "fdopen", FailingLog)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_kw: runner)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    assert launcher.main(["python", "tests/run_gate.py"]) != 0
    assert signals == [(runner.pid, launcher.signal.SIGINT)]
    assert runner.stdout.read() == ""
    output = capsys.readouterr()
    assert "remote gate finishes" in output.out
    assert "complete" in output.err


def test_unreadable_pipe_is_closed_and_failure_survives_child_success(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[tuple[int, int]] = []
    runner = Runner(0)

    class Unreadable:
        closed = False

        def __iter__(self) -> Unreadable:
            return self

        def __next__(self) -> str:
            raise OSError(5, "Input/output error")

        def close(self) -> None:
            self.closed = True

    output = Unreadable()
    monkeypatch.setattr(runner, "stdout", output)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_kw: runner)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    assert launcher.main(["python", "tests/run_gate.py"]) != 0
    assert signals == [(runner.pid, launcher.signal.SIGINT)]
    assert output.closed


def test_signal_during_log_write_does_not_reenter_buffered_io(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    signals: list[tuple[int, int]] = []
    runner = Runner(130)
    real_open = launcher.os.fdopen

    class InterruptedLog:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.file = real_open(*args, **kwargs)
            self.writing = False
            self.interrupted = False

        def __enter__(self) -> InterruptedLog:
            return self

        def __exit__(self, *_args: Any) -> None:
            self.close()

        def close(self) -> None:
            self.file.close()

        def write(self, text: str) -> Any:
            if self.writing:
                raise RuntimeError("reentrant call inside buffered writer")
            self.writing = True
            try:
                if "[output]" in text and not self.interrupted:
                    self.interrupted = True
                    _request_signal(launcher, launcher.signal.SIGINT)
                return self.file.write(text)
            finally:
                self.writing = False

        def flush(self) -> None:
            self.file.flush()

    monkeypatch.setattr(launcher.os, "fdopen", InterruptedLog)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_kw: runner)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    assert launcher.main(["python", "tests/run_gate.py"]) == 130
    assert signals == [(runner.pid, launcher.signal.SIGINT)]
    assert runner.stdout.read() == ""
    saved = next(tmp_path.glob("test-runpod-*.log")).read_text()
    assert "[interrupt]" in saved and "remote gate finishes" in saved
    assert "exit=130" in saved


@pytest.mark.parametrize("destination", ["console", "log"])
@pytest.mark.parametrize("failure", ["ascii", "closed"])
@pytest.mark.parametrize("remote_exit", [0, 7])
def test_unusable_output_cancels_but_ascii_console_remains_usable(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], destination: str, failure: str,
    remote_exit: int,
) -> None:
    signals: list[tuple[int, int]] = []
    unusable = destination == "log" or failure == "closed"
    expected = remote_exit or int(unusable)
    runner = Runner(remote_exit)
    runner.stdout = io.StringIO("Русский вывод\ncleanup finished\n")
    real_open = launcher.os.fdopen
    opened: list[Any] = []

    def capture_log(*args: Any, **kwargs: Any) -> Any:
        if destination == "log" and failure == "ascii":
            kwargs["encoding"] = "ascii"
        file = real_open(*args, **kwargs)
        opened.append(file)
        return file

    def start(*_args: Any, **_kwargs: Any) -> Runner:
        if destination == "log" and failure == "closed":
            opened[0].close()  # It becomes unusable after the startup record was written.
        return runner

    monkeypatch.setattr(launcher.os, "fdopen", capture_log)
    monkeypatch.setattr(launcher.subprocess, "Popen", start)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    with monkeypatch.context() as local:
        if destination == "console":
            console = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
            if failure == "closed":
                console.close()
            local.setattr(launcher.sys, "stdout", console)
        result = launcher.main(["python", "tests/run_gate.py"])

    assert result == expected
    assert signals == ([(runner.pid, launcher.signal.SIGINT)] if unusable else [])
    assert runner.stdout.read() == ""
    captured = capsys.readouterr()
    assert f"[complete] exit={expected}" in captured.err
    if destination == "console":
        saved = next(tmp_path.glob("test-runpod-*.log")).read_text()
        assert "cleanup finished" in saved and "Русский вывод" in saved
    else:
        assert "cleanup finished" in captured.out


def test_buffered_full_log_close_preserves_runner_exit(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    signals: list[tuple[int, int]] = []
    runner = Runner(7)

    class DiskFull(io.RawIOBase):
        writes = 0

        def writable(self) -> bool:
            return True

        def write(self, data: Any) -> int:
            self.writes += 1
            if self.writes > 1:
                raise OSError(28, "No space left on device")
            return len(data)

    def full_log(fd: int, *_args: Any, **_kwargs: Any) -> io.TextIOWrapper:
        os.close(fd)
        return io.TextIOWrapper(io.BufferedWriter(DiskFull()), encoding="utf-8")

    monkeypatch.setattr(launcher.os, "fdopen", full_log)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_kw: runner)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    assert launcher.main(["no-cloud-test"]) == 7
    assert signals == [(runner.pid, launcher.signal.SIGINT)]
    assert runner.stdout.read() == ""
    assert "[complete] exit=7" in capsys.readouterr().err


@pytest.mark.parametrize("destination", ["stdout", "stderr"])
def test_failed_buffered_console_does_not_replace_exit_during_python_shutdown(
    tmp_path: Path, destination: str,
) -> None:
    import subprocess
    import sys

    child = r"""
import importlib.util
import io
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("launcher_probe", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.LOG_DIR = Path(sys.argv[2])

class ClosedPipe(io.RawIOBase):
    def writable(self):
        return True

    def write(self, data):
        raise BrokenPipeError(32, "Broken pipe")

setattr(sys, sys.argv[3], io.TextIOWrapper(io.BufferedWriter(ClosedPipe()), encoding="utf-8"))

def no_cloud_launch(argv, log):
    log.output("runner output\n")
    log.output("cleanup finished\n")
    return 7

module._launch = no_cloud_launch
raise SystemExit(module.main(["no-cloud-test"]))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", child, str(ROOT / "scripts/test_runpod.py"),
         str(tmp_path), destination],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 7, result.stderr
    saved = next(tmp_path.glob("test-runpod-*.log")).read_text()
    assert "cleanup finished" in saved and "[complete] exit=7" in saved


def test_remote_gate_installs_headless_openscad_dependencies(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []

    def start(command: list[str], **_kwargs: Any) -> Runner:
        commands.append(command)
        return Runner(0)

    monkeypatch.setattr(launcher.subprocess, "Popen", start)
    assert launcher.main(["no-cloud-test"]) == 0
    (command,) = commands
    packages = set(command[command.index("--apt") + 1].split(","))
    assert {"openscad", "xvfb", "xauth"} <= packages


@pytest.mark.parametrize("remote_exit", [0, 7])
def test_ascii_process_keeps_utf8_log_and_remote_exit(tmp_path: Path, remote_exit: int) -> None:
    import subprocess
    import sys

    child = r"""
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("launcher", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.LOG_DIR = Path(sys.argv[2])
def no_cloud(argv, log):
    log.output("Русский вывод\n")
    return int(sys.argv[3])
module._launch = no_cloud
raise SystemExit(module.main(["no-cloud-test"]))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", child, str(ROOT / "scripts/test_runpod.py"),
         str(tmp_path), str(remote_exit)],
        env=dict(os.environ, PYTHONIOENCODING="ascii:strict"),
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == remote_exit, result.stderr
    assert r"\u0420\u0443" in result.stdout
    saved = next(tmp_path.glob("test-runpod-*.log")).read_text(encoding="utf-8")
    assert "Русский вывод" in saved and f"[complete] exit={remote_exit}" in saved
