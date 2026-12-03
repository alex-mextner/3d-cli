"""Only typed communication failures before PAUSE may request a new captured trigger."""
from __future__ import annotations

import errno
from pathlib import Path

import pytest
from test_auto_pause_native_binding import captured_event
from test_printer_auto_pause import Clock, FakePrinter, pauser

from printer_ops.base import PrinterCommError, PrinterRefused, UnsupportedOperation


def _permission_wrapped() -> PrinterCommError:
    error = PrinterCommError("native request failed")
    error.__cause__ = PermissionError(errno.EACCES, "access denied")
    return error


@pytest.mark.parametrize(("operation", "error", "retry"), [
    ("status", PrinterCommError("native state unavailable"), "native_read"),
    ("history", TimeoutError("native history timed out"), "native_read"),
    ("history", ConnectionResetError("native connection reset"), "native_read"),
    ("history", OSError(errno.EHOSTUNREACH, "native host unreachable"), "native_read"),
    ("history", PermissionError(errno.EACCES, "access denied"), None),
    ("history", _permission_wrapped(), None),
    ("history", PrinterRefused("explicit refusal"), None),
    ("history", UnsupportedOperation("history unavailable"), None),
    ("history", RuntimeError("unexpected implementation failure"), None),
    ("history", FileNotFoundError(errno.ENOENT, "missing configuration"), None),
])
def test_native_read_receipt_never_invents_current_job_or_retries_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    operation: str, error: Exception, retry: str | None,
) -> None:
    printer, clock = FakePrinter(), Clock()
    def failed_read(*_args: object) -> None:
        raise error
    monkeypatch.setattr(printer, operation, failed_read)
    claims = tmp_path / "claims"

    result = pauser(printer, clock, claims).pause([captured_event()])

    assert result is not None and result.outcome == "failed"
    assert result.action_status == "known_unsent" and result.retry_reason == retry
    assert (result.job_id, result.filename, result.job_start) == (None, None, None)
    assert result.to_event().data["retry_reason"] == retry
    assert printer.pauses == 0 and not claims.exists()
