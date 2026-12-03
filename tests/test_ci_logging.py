"""The CI transcript remains private and UTF-8 when console destinations fail."""
from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def logging_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_logging_under_test", ROOT / "scripts/test_ci_log.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_private_utf8_log_has_unique_path_and_visible_progress(
    logging_module: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    first = logging_module.RunLog.create(directory=tmp_path)
    second = logging_module.RunLog.create(directory=tmp_path)
    assert first.path != second.path
    assert first.path.stat().st_mode & 0o777 == 0o600
    first.record("start", f"CI gate; log={first.path}")
    first.output("Русский вывод\n")
    first.record("complete", f"exit=7 log={first.path}")
    first.close()
    second.close()
    saved = first.path.read_text(encoding="utf-8")
    assert "Русский вывод" in saved and "[complete] exit=7" in saved
    captured = capsys.readouterr()
    assert "Русский вывод" in captured.out
    assert captured.err.count(str(first.path)) == 2


def test_ascii_console_is_escaped_without_losing_utf8_log(
    logging_module: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = io.BytesIO()
    console = io.TextIOWrapper(destination, encoding="ascii")
    file = io.StringIO()
    log = logging_module.RunLog(file)
    with monkeypatch.context() as local:
        local.setattr(logging_module.sys, "stdout", console)
        log.output("Русский вывод\n")
    assert not log.failed and r"\u0420\u0443" in destination.getvalue().decode("ascii")
    assert "Русский вывод" in file.getvalue()


def test_buffered_disk_failure_and_close_are_contained(
    logging_module: ModuleType, capsys: pytest.CaptureFixture[str],
) -> None:
    class FullDisk(io.RawIOBase):
        def writable(self) -> bool:
            return True

        def write(self, _value: Any) -> int:
            raise OSError(28, "No space left on device")

    file = io.TextIOWrapper(io.BufferedWriter(FullDisk()), encoding="utf-8")
    log = logging_module.RunLog(file)
    log.output("remote output\n")
    log.close()
    assert log.failed and log.file_failed
    assert "remote output" in capsys.readouterr().out


@pytest.mark.parametrize("destination", ["stdout", "stderr"])
def test_failed_standard_stream_cannot_replace_exit_with_120(
    tmp_path: Path, destination: str,
) -> None:
    child = r"""
import importlib.util, io, sys
spec = importlib.util.spec_from_file_location("ci_log", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
class Broken(io.RawIOBase):
    def writable(self): return True
    def write(self, value): raise BrokenPipeError(32, "Broken pipe")
setattr(sys, sys.argv[2], io.TextIOWrapper(io.BufferedWriter(Broken()), encoding="utf-8"))
log = module.RunLog(io.StringIO())
log.record("progress", "remote output")
log.output("remote output\n")
assert log.failed
raise SystemExit(7)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", child, str(ROOT / "scripts/test_ci_log.py"), destination],
        capture_output=True, timeout=5, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
    )
    assert result.returncode == 7, result.stderr


def test_closed_log_is_a_failure_even_when_console_works(
    logging_module: ModuleType, capsys: pytest.CaptureFixture[str],
) -> None:
    file = io.StringIO()
    file.close()
    log = logging_module.RunLog(file)
    log.record("progress", "remote output")
    log.close()
    assert log.failed and log.file_failed
    assert "remote output" in capsys.readouterr().err
