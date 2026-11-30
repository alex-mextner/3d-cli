"""cancel_guard.py — the one door to a print cancel: the owner's own `3d printer cancel`, nothing else (Refs #789).

WHY (2026-11-30): a monitor cancelled `charging-shelf-body-u1-2258d88a95e48a75.gcode` by mistake (#789). A
  pause is always safe to undo and a wrong cancel is not, so the owner ordered: monitoring only pauses, and an
  agent never cancels without the owner's fresh, explicit consent for that exact printer and job.

WHAT: three small rules, all enforced where the bytes would leave for the printer, not in a caller:
  `OwnerCancel`            an INTENT token, not authentication: it proves that the printer name and the job file
                           TYPED to `3d printer cancel` are the printer and the job running now (a typo and
                           wrong-job check) and, when the printer keeps a history, that native job's id. It is made
                           only by `confirm_owner_cancel`, in-process, and used once by the adapter call that
                           follows; nothing stores or replays it. Whether the OWNER agreed is not something code can
                           know: that is the conversation, and AGENTS.md forbids an agent to run the command without
                           it;
  `require_owner_cancel`   every adapter's `cancel(consent)` calls it first: no token, another printer's token, a
                           token for a job that is not the one running NOW (the file, and the native history job when
                           the token carries one) -> `PrinterRefused`, nothing is sent;
  `refuse_cancelling_script` a G-code line that cancels (CANCEL_PRINT, SDCARD_RESET_FILE) is refused by
                           `run_gcode`/`gcode_request`, so `printer macro run CANCEL_PRINT` is no way around it.

A flag (`--yes`, `--confirm-*`) is NOT the owner's approval, it only proves the exact names were read. The approval
is the owner saying so in the conversation; no monitor, guard, vision loop, subscription or agent callback makes an
`OwnerCancel` (tests/test_printer_pause_only.py scans for that). Native firmware protections (thermal runaway,
Klipper shutdown) are hardware and are not touched here.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

from printer_ops.base import (
    Adapter,
    PrinterCommError,
    PrinterRefused,
    UnsupportedOperation,
)

CMD: Final = "printer cancel"
# Never sent through a script: they end the running job (CANCEL_PRINT clears it and drops the homing).
CANCELLING_COMMANDS: Final = frozenset({"CANCEL_PRINT", "SDCARD_RESET_FILE"})
_SEAL: Final = object()

_NO_MONITOR_CANCEL = (
    "Monitoring only PAUSES a print; pause it (3d printer -n NAME pause; a creality-stock adapter has no pause: tell the owner) and ask the owner.",
    "A cancel needs the owner's fresh explicit consent for that exact printer and job, then: "
    "3d printer cancel NAME --yes --confirm-printer NAME --confirm-job FILE.gcode",
)


@dataclass(frozen=True)
class OwnerCancel:
    """The typed intent to cancel ONE job on ONE printer (not the owner's authentication); make it with
    `confirm_owner_cancel` only. `job_id` is the printer history's id of the job running when it was made (None:
    the printer keeps no readable history, the file name alone binds it)."""

    printer: str
    job: str
    job_id: str | None = None
    _seal: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._seal is not _SEAL:
            raise PrinterRefused(
                "an OwnerCancel is made only by confirm_owner_cancel, from the typed printer and job",
                command=CMD,
                remediation=list(_NO_MONITOR_CANCEL),
            )


def native_job_id(adapter: Adapter, filename: str | None) -> str | None:
    """The history id of the job `filename` that runs now: the newest record, still in progress, of that file. None
    only when the history cannot be read at all (no history component, a dead endpoint, an adapter without one): the
    file name then binds alone. A history that ANSWERS but does not show this job running (no record, a finished
    one, another file: it lags behind, or the file was started again) cannot confirm it, and the cancel is refused
    here rather than sent against whatever job runs a moment later. Read-only."""
    try:
        records = adapter.history(1)
    except (PrinterCommError, UnsupportedOperation):
        return None
    record = records[0] if records else None
    if (
        record is not None
        and record.status == "in_progress"
        and record.filename == filename
        and record.job_id
    ):
        return record.job_id
    shown = (
        f"{record.job_id} ({record.status}, {record.filename})"
        if record is not None
        else "no job"
    )
    raise PrinterRefused(
        f"{adapter.name}: the job history shows {shown}, not {filename!r} running: it cannot confirm which job "
        "this is, so nothing was cancelled",
        command=CMD,
        remediation=[
            f"Wait a moment, re-read it: 3d printer status {adapter.name}, then type the job again"
        ],
    )


def confirm_owner_cancel(
    printer: str,
    running_job: str | None,
    typed_printer: str | None,
    typed_job: str | None,
    job_id: str | None = None,
) -> OwnerCancel:
    """The token for `printer`'s running job, when the typed printer and job file are exactly that printer and that
    job; `job_id` (from `native_job_id`) pins the native job as well. It is an intent and typo check only."""
    if typed_printer != printer:
        raise PrinterRefused(
            f"the typed printer {typed_printer!r} is not {printer!r}: nothing was cancelled",
            command=CMD,
            remediation=[f"Type the printer you mean: --confirm-printer {printer}"],
        )
    if not running_job or typed_job != running_job:
        raise PrinterRefused(
            f"{printer} runs job {running_job or '(none)'!r}, not the typed {typed_job!r}: nothing was cancelled",
            command=CMD,
            remediation=[
                f"Re-read it: 3d printer status {printer}",
                "Type the job file the owner agreed to cancel: --confirm-job FILE.gcode",
            ],
        )
    return OwnerCancel(printer, running_job, job_id, _SEAL)


def require_owner_cancel(
    consent: OwnerCancel | None,
    printer: str,
    running_job: Callable[[], str | None],
    running_job_id: Callable[[], str | None] | None = None,
) -> None:
    """Called first by every adapter's `cancel`: refuse unless the token is for THIS printer and for the job it runs
    NOW (`running_job` / `running_job_id` read it from the printer, only after the first two checks passed): a token
    made for job A never cancels job B that took its place, nor the same file started again as a new native job (when
    the token carries the history id, `running_job_id` must return it: an unreadable history is a refusal)."""
    if consent is None:
        raise PrinterRefused(
            f"{printer}: a print cancel needs the owner's consent; monitoring and agents never cancel",
            command=CMD,
            remediation=list(_NO_MONITOR_CANCEL),
        )
    if consent.printer != printer:
        raise PrinterRefused(
            f"{printer}: the consent is for another printer ({consent.printer}): nothing was cancelled",
            command=CMD,
            remediation=list(_NO_MONITOR_CANCEL),
        )
    live = running_job()
    if live != consent.job:
        raise PrinterRefused(
            f"{printer}: the consent is for job {consent.job!r}, the printer runs {live or '(none)'!r} now: "
            "nothing was cancelled",
            command=CMD,
            remediation=[
                f"Re-read it: 3d printer status {printer}",
                *_NO_MONITOR_CANCEL,
            ],
        )
    if consent.job_id is None:
        return
    live_id = running_job_id() if running_job_id is not None else None
    if live_id != consent.job_id:
        raise PrinterRefused(
            f"{printer}: the consent is for native job {consent.job_id!r} of {consent.job!r}, the history shows "
            f"{live_id or 'no running job (or no readable history)'} now: nothing was cancelled",
            command=CMD,
            remediation=[
                f"Re-read it: 3d printer status {printer}",
                *_NO_MONITOR_CANCEL,
            ],
        )


_LINE_NUMBER = re.compile(
    r"^N\d+\s*", re.IGNORECASE
)  # Klipper ignores `N123 ` before a command
_CHECKSUM = re.compile(r"\*\d+\s*$")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _command_of(text: str) -> str | None:
    """The cancelling command `text` begins with (after quotes and a Klipper line number), else None."""
    found = _NAME.match(_LINE_NUMBER.sub("", text.strip().strip("\"'").strip()))
    if found and found.group().upper() in CANCELLING_COMMANDS:
        return found.group().upper()
    return None


def _cancelling_word(line: str) -> str | None:
    """The cancelling command a G-code line runs or schedules, else None. It is the command itself (after a line
    number and before a comment or checksum) or what follows any `=` of a parameter: Mainsail's
    `SET_PAUSE_NEXT_LAYER MACRO=CANCEL_PRINT` runs that macro at the next layer, and Klipper drops a line number
    (`MACRO=N123CANCEL_PRINT`, `MACRO="N1 CANCEL_PRINT"`) before it runs it. Only the leading NAME counts
    (`CANCEL_PRINT#x`, `"cancel_print"`, `CANCEL_PRINT.` all run it), so trailing junk hides nothing."""
    code = _CHECKSUM.sub("", line.split(";", 1)[0].strip())
    code = _LINE_NUMBER.sub("", code)
    if not code.split():
        return None
    candidates = [
        code.split()[0],
        *(code[i + 1 :] for i, c in enumerate(code) if c == "="),
    ]
    return next((name for name in map(_command_of, candidates) if name), None)


def refuse_cancelling_script(printer: str, script: str) -> None:
    """Refuse a G-code script that cancels the running job: a CANCEL_PRINT / SDCARD_RESET_FILE line, with or without
    a line number, or a command that takes one of them as a callback parameter."""
    for line in script.splitlines():
        name = _cancelling_word(line)
        if name is not None:
            raise PrinterRefused(
                f"{printer}: {name} cancels the print; no script, macro or alias may send it",
                command=CMD,
                remediation=list(_NO_MONITOR_CANCEL),
            )
