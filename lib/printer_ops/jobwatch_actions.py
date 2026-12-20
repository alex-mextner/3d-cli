"""jobwatch_actions.py — what `3d printer watch NAME --job` DOES when the print is lost.

Order, because every second of a lost print costs filament and a failed print can hurt the hotend:
  1. save the frames and the findings (local files, instant);
  2. STOP the job: `adapter.pause()`, after re-reading the printer and binding it to the
     job that was watched (printing/paused AND the same file; never another job, never an idle printer),
     once per job, verified in the printer state;
  3. RING the owner: `tg call me --say "<russian text>"`;
  4. the klippy.log lines of the job (`3d printer evidence`, GET only) into the same folder;
  5. TELL the owner: `tg --tag problem --photo FRAME "<text>"` (the frame that showed it), with the glue line of
     printer_ops/glue.py when a fresh glue layer is due on the plate (and the command that records it).
Every step runs even when an earlier one failed: a failed pause still calls, a failed call still messages.
The outcome (what was sent, what was verified, which step failed) is printed as one JSON line and saved as
`outcome.json` next to the evidence.

SAFETY: the only printer write is PAUSE (Moonraker `printer/print/pause`); never a cancel (#789), no G-code, no
axis, no resume, no start. `dry_run` sends NOTHING (printer or phone) and prints what it would; `tg_dry_run`
prints the two tg command lines instead of running them but still pauses the job. Nothing here runs the real `tg`
under pytest (watch_sinks.run_real_tg refuses). A `cancel` handed to the Responder is refused and becomes a
pause; the adapters refuse a cancel without the owner's consent anyway (cancel_guard.py). The job is bound by
file AND history id: another native job with the same file name is never touched (only the owner is told).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from printer_ops.base import (
    ACTIVE_JOB_STATES,
    PAUSED,
    Adapter,
    PrinterCommError,
    PrinterRefused,
    UnsupportedOperation,
)
from printer_ops.jobwatch import Finding

Runner = Callable[..., "subprocess.CompletedProcess[str]"]
NEVER_CANCELS = "refused: monitoring never cancels a print (#789); a lost print is paused and the owner decides"


@dataclass(frozen=True)
class Bound:
    """The job being watched: the printer asks for nothing else to be stopped."""

    printer: str
    filename: str
    job_id: str | None = None
    history_read: bool = False  # the history answered at bind time (job_id None then: it did not show this job yet)


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Outcome:
    printer: str
    job: str
    action: str  # pause | alert
    dry_run: bool
    findings: list[dict[str, Any]]
    evidence_dir: str
    steps: list[Step] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.steps.append(Step(name, ok, detail))

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def bind(adapter: Adapter) -> Bound:
    """Bind to the job printing now (file, and the history job id when the printer keeps one)."""
    st = adapter.status()
    if st.state not in ACTIVE_JOB_STATES or not st.filename:
        raise PrinterRefused(
            f"{adapter.name} is {st.state} [{st.raw_state}]: there is no job to watch",
            command="printer watch --job",
            remediation=[
                f"Start the job first: 3d printer start {adapter.name} FILE.gcode --yes"
            ],
        )
    job_id = None
    history_read = False
    try:
        records = adapter.history(1)
        history_read = True
        if (
            records
            and records[0].status == "in_progress"
            and records[0].filename == st.filename
        ):
            job_id = records[0].job_id
    except Exception:  # noqa: BLE001 — a printer without history still gets watched
        job_id = None
    return Bound(adapter.name, st.filename, job_id, history_read)


class Responder:
    def __init__(
        self,
        adapter: Adapter,
        bound: Bound,
        *,
        out_dir: Path,
        dry_run: bool = False,
        tg_dry_run: bool = False,
        runner: Runner | None = None,
        tg_binary: str | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        verify_s: float = 20.0,
        evidence_fn: Callable[[str, str | None, Path], str] | None = None,
        echo: Callable[[str], None] = print,
        glue_note: Callable[[str], str | None] | None = None,
        telegram_topic: int | None = None,
    ) -> None:
        self.adapter, self.bound = adapter, bound
        if telegram_topic is not None and (isinstance(telegram_topic, bool) or not isinstance(telegram_topic, int) or telegram_topic <= 0):
            from errors import UsageError
            raise UsageError("telegram_topic must be a positive integer")
        self.telegram_topic = telegram_topic
        self.out_dir, self.dry_run, self.tg_dry_run = (
            out_dir,
            dry_run,
            tg_dry_run or dry_run,
        )
        self.runner, self.tg_binary = runner, tg_binary
        self.clock, self.sleep, self.verify_s = clock, sleep, verify_s
        self.evidence_fn = evidence_fn or klippy_evidence
        self.echo = echo
        self.glue_note = glue_note or (lambda printer: glue_tg_note(printer, adapter))
        self.acted = False  # the PAUSE goes out once per watch

    # -- 1. files

    def evidence_dir(self, now: float) -> Path:
        stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        d = self.out_dir / f"{stamp}-{self.bound.printer}-jobwatch"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def save_files(
        self,
        d: Path,
        files: dict[str, str | None],
        findings: list[Finding],
        extra: dict[str, Any],
    ) -> str | None:
        """Copy the frames in, write finding.json; -> the path of the frame to send (annotated first)."""
        sent: str | None = None
        for name, src in files.items():
            if src and Path(src).is_file():
                shutil.copyfile(src, d / name)
                if sent is None and name.startswith("frame"):
                    sent = str(d / name)
        doc = {
            "printer": self.bound.printer,
            "job": self.bound.filename,
            "job_id": self.bound.job_id,
            "findings": [asdict(f) for f in findings],
            **extra,
        }
        (d / "finding.json").write_text(
            json.dumps(doc, indent=1, default=str) + "\n", encoding="utf-8"
        )
        return sent

    # -- 2. stop

    def stop(self, action: str, out: Outcome) -> None:
        if action != "pause":
            out.add(action, False, NEVER_CANCELS)
            return
        if self.acted:
            out.add(action, False, "already acted on this job")
            return
        try:
            st = self.adapter.status()
        except PrinterCommError as exc:
            out.add(action, False, f"printer unreadable, nothing sent: {exc.message}")
            return
        why = self.refusal(action, st.state, st.filename)
        if why:
            out.add(action, False, why)
            return
        other = self.other_job()
        if other:
            out.add(action, False, other)
            out.action = "alert"
            return
        if self.dry_run:
            out.add(
                action, True, f"dry run: would send {action} to {self.bound.printer}"
            )
            return
        self.acted = True
        self.send(action, out)

    def refusal(self, action: str, state: str, filename: str | None) -> str | None:
        if state not in ACTIVE_JOB_STATES:
            return f"the printer is {state}: no job to {action}"
        if filename != self.bound.filename:
            return f"the printer runs {filename}, not the watched {self.bound.filename}: refused"
        if action == "pause" and state == PAUSED:
            return "already paused (by the printer)"
        return None

    def other_job(self) -> str | None:
        """Why the job running now is NOT (or cannot be shown to be) the watched one although the file name is the
        same: a new native job (the owner started the file again) has another history id, and a history that answered
        at bind time without showing this job (it lags) never tied the watch to one. A printer that keeps no history
        (or whose history cannot be read now) cannot tell, and a pause is the safe side."""
        if self.bound.job_id is None and not self.bound.history_read:
            return None
        try:
            records = self.adapter.history(1)
        except (PrinterCommError, UnsupportedOperation):
            return None
        live = records[0] if records and records[0].status == "in_progress" else None
        if (
            live is not None
            and self.bound.job_id is not None
            and live.job_id == self.bound.job_id
        ):
            return None
        # a history that answers but does not show the watched job running (the newest record is another job, a
        # finished one, or there is none) cannot prove it is the same job: the owner is told, nothing is paused
        shown = f"job {live.job_id} runs" if live is not None else "no running job is"
        watched = (
            self.bound.job_id
            or "(its history id was never established: the history lagged at the start)"
        )
        return (
            f"the history shows {shown} now, not the watched job {watched} ({self.bound.filename}): "
            "it cannot confirm this is the same job (a different job may have the same file name); nothing was "
            "touched, the owner is told"
        )

    def send(self, action: str, out: Outcome) -> None:
        if (
            action != "pause"
        ):  # the lowest door of the monitor: nothing but a pause goes to the adapter
            out.add(action, False, NEVER_CANCELS)
            return
        try:
            self.adapter.pause()
        except PrinterCommError as exc:
            out.add(action, False, f"the printer did not accept it: {exc.message}")
            return
        state = self.wait_for((PAUSED,))
        out.add(
            action,
            state is not None,
            f"sent; the printer is now {state}"
            if state
            else f"sent, but the printer never showed {action}",
        )

    def wait_for(self, states: tuple[str, ...]) -> str | None:
        deadline = self.clock() + self.verify_s
        while True:
            try:
                state = self.adapter.status().state
            except PrinterCommError:
                state = ""
            if state in states:
                return state
            if self.clock() >= deadline:
                return None
            self.sleep(1.0)

    # -- 3. and 5. the phone

    def tg(self, argv: list[str], out: Outcome, name: str) -> bool:
        line = " ".join(_quote(a) for a in argv)
        if self.tg_dry_run:
            self.echo(json.dumps({"would_run": argv}, ensure_ascii=False))
            out.add(name, True, f"dry run: {line}")
            return True
        runner = self.runner or _real_runner()
        try:
            r = runner(argv, text=True, capture_output=True, timeout=180)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            out.add(name, False, f"{line}: {exc}")
            return False
        ok = r.returncode == 0
        out.add(
            name,
            ok,
            line
            if ok
            else f"{line}: exit {r.returncode}: {(r.stderr or r.stdout or '').strip()[:1200]}",
        )
        return ok

    def call(self, text: str, out: Outcome) -> None:
        self.tg([self.tg_binary or "tg", "call", "me", "--say", text], out, "call")

    def message(
        self, text: str, frame: str | None, out: Outcome, reference: str | None = None
    ) -> None:
        """The owner's message: the frame that showed the problem and, next to it, the RAW stored reference the
        judge compared it against (`reference`), so the owner can see both pictures, not only a path."""
        from printer_ops.jobwatch_message import format_notice

        binary = self.tg_binary or "tg"
        formatted = format_notice(text, out)
        photos = [p for p in (frame, reference) if p]
        topic = ["--topic", str(self.telegram_topic)] if self.telegram_topic is not None else []
        rich = [
            binary,
            "--tag",
            "problem",
            *topic,
            "--format", "html",
            *(a for p in photos for a in ("--photo", p)),
            formatted,
        ]
        if not self.tg(rich, out, "message") and not self.tg_dry_run:
            # Keep the same validated structure when only an attachment/send fails.
            self.tg([binary, "--tag", "problem", *topic, "--format", "html", formatted], out, "message_plain")

    def reference_note(self, d: Path) -> tuple[str | None, str | None]:
        """-> (the raw reference picture, one line of its metadata) saved in the evidence folder `d` by
        `save_files` (None, None when this watch never had a stored reference)."""
        image = d / "baseline.jpg"
        try:
            meta = json.loads((d / "baseline.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if not image.is_file() or not isinstance(meta, dict):
            return None, None
        ts = meta.get("ts")
        taken = (
            datetime.fromtimestamp(float(ts), timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
            if isinstance(ts, (int, float))
            else "time unknown"
        )
        line = (
            f"Reference (raw, 2nd photo): id {meta.get('id')}, taken {taken}, Z {meta.get('z')}, "
            f"light {meta.get('light')} (verified {meta.get('light_verified')}), status {meta.get('status')}, "
            f"generation {meta.get('generation')}, sha256 {meta.get('sha256')}; "
            f"metadata: {d / 'baseline.json'}"
        )
        return str(image), line

    # -- 4. klippy lines

    def job_evidence(self, d: Path, out: Outcome) -> None:
        if self.dry_run:
            out.add("klippy_evidence", True, "dry run: not fetched")
            return
        try:
            out.add(
                "klippy_evidence",
                True,
                self.evidence_fn(self.bound.printer, self.bound.job_id, d),
            )
        except Exception as exc:  # noqa: BLE001 — partial evidence is kept, the alerts still go out
            out.add("klippy_evidence", False, f"{exc.__class__.__name__}: {exc}")

    # -- all of it

    def respond(
        self,
        action: str,
        findings: list[Finding],
        *,
        layer: int | None,
        files: dict[str, str | None],
        extra: dict[str, Any],
    ) -> Outcome:
        now = self.clock()
        d = self.evidence_dir(now)
        requested = action
        if (
            action == "cancel"
        ):  # monitoring never cancels: the pause is what a lost print gets
            action = "pause"
        out = Outcome(
            self.bound.printer,
            self.bound.filename,
            action,
            self.dry_run,
            [asdict(f) for f in findings],
            str(d),
        )
        frame = self.save_files(d, files, findings, extra)
        out.add("evidence_files", True, str(d))
        if requested != action:
            out.add(requested, False, NEVER_CANCELS)
        if action == "pause":
            self.stop(action, out)
            action = out.action  # an identity mismatch downgraded the pause to an alert
        text = owner_text(self.bound, action, findings, layer, out)
        if action != "alert":
            self.call(text, out)
        if action == "pause":
            self.job_evidence(d, out)
        glue = self.glue_note(self.bound.printer)
        reference, ref_line = self.reference_note(d)
        self.message(
            text
            + (f"\n{glue}" if glue else "")
            + (f"\n{ref_line}" if ref_line else "")
            + f"\nEvidence: {d}",
            frame,
            out,
            reference,
        )
        (d / "outcome.json").write_text(
            json.dumps(out.to_json(), indent=1, default=str) + "\n", encoding="utf-8"
        )
        self.echo(
            json.dumps({"jobwatch": out.to_json()}, ensure_ascii=False, default=str)
        )
        return out


def owner_text(
    bound: Bound, action: str, findings: list[Finding], layer: int | None, out: Outcome
) -> str:
    """The call/message, in Russian (the owner's language): what the DETECTOR reported (never stated as a physical
    fact: a pixel comparison cannot know that a part detached), what was done and whether the printer confirmed it."""
    stopped = any(
        s.name == action and s.ok and not s.detail.startswith("dry run")
        for s in out.steps
    )
    where = f", слой {layer}" if layer is not None else ""
    what = "; ".join(f.text for f in findings[:2])
    if action == "alert":
        return (
            f"{bound.printer}: печать {bound.filename}{where}: детектор сообщает: {what}. "
            "Принтер не трогал. Это вывод детектора по кадру, а не проверенный факт: посмотрите кадр и эталон."
        )
    did = (
        "Печать на ПАУЗЕ, принтер её показывает"
        if stopped
        else "Пауза НЕ подтверждена принтером: поставьте печать на паузу сами"
    )
    return (
        f"{bound.printer}: печать {bound.filename}{where}: детектор сообщает: {what}. {did}. "
        "Это вывод детектора по кадру, а не проверенный факт: посмотрите кадр и эталон. "
        "Возобновление и отмена только по вашему слову."
    )


def klippy_evidence(printer: str, job_id: str | None, d: Path) -> str:
    """`3d printer evidence` of the job (GET only) into `d`; -> its one-line summary."""
    import contextlib
    import io

    from printer_ops.evidence import run as evidence

    argv = [printer, "--out", str(d)] + (["--job", job_id] if job_id else ["--last"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = evidence(argv)
    return f"rc {rc}: " + (buf.getvalue().strip().splitlines() or ["evidence saved"])[0]


def glue_tg_note(printer: str, adapter: Adapter) -> str | None:
    """The glue line of the message when a fresh layer is due (printer_ops/glue.py; never raises); prints are
    counted from the job history of the watched printer."""
    from printer_ops.glue import adapter_history, tg_note

    return tg_note(printer, history_for=lambda _name: adapter_history(adapter))


def _real_runner() -> Runner:
    from printer_ops.watch_sinks import run_real_tg

    return run_real_tg


def _quote(a: str) -> str:
    return (
        a
        if a and all(c.isalnum() or c in "-_./:=@" for c in a)
        else json.dumps(a, ensure_ascii=False)
    )


def find_tg() -> str | None:
    from printer_ops.watch_sinks import find_tool

    return find_tool("tg")


__all__ = [
    "Bound",
    "Outcome",
    "Responder",
    "bind",
    "find_tg",
    "klippy_evidence",
    "owner_text",
]
