"""jobwatch_message.py — the owner's Telegram message of `3d printer watch NAME --job`, shaped so tg delivers it.

Reached from printer_ops.jobwatch_actions.Responder.message for every alert, pause and cancel of the job monitor.

tg refuses two things this message used to do (exit 1, nothing sent):
  * the intent gate (tg-cli#706) blocks a `--tag problem` text that is not in the problem format: Context prose,
    evidence / where to look in <code>, Already tried with its result, Doing now, >= 2 headings, <hr>, and no
    visual line (a <p>, not a list item) over 350 characters;
  * the dimension gate (tg-cli#785) blocks any image from a 3D project unless it is a camera frame sent with
    `--kind camera` and stored under the 3d-cli vision cache (`<cache>/vision/evidence/`), without a render word
    in its name and without a `.dims.json` sidecar.
Past bug (cat-key-rack on the U1, 2026-12-16): every alert of the watch was refused because the evidence path was
bare prose and the detector text one long paragraph, so the owner got nothing while the log only said
"alert delivery FAILED". The messages report recorded steps only, never an invented action.
"""

from __future__ import annotations

import re
import shutil
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from printer_ops.jobwatch_actions import Outcome

# steps of the outcome that are checks or printer actions, reported under "Уже сделал"
_DONE_STEPS = ("evidence_files", "pause", "cancel", "call", "klippy_evidence")
_SENTENCE_END = re.compile(r"(?<=[.!])\s+")


def _attempt(name: str, ok: bool, detail: str) -> str:
    result = "успешно" if ok else "не выполнено"
    # the call's detail is the whole `tg call me --say …` line: the owner heard that text already
    shown = "tg call me" if name == "call" else detail
    return f"<li>Проверил результат этапа {escape(name)}; результат — {result}: {escape(shown)}</li>"


def _recovery(out: Outcome) -> str:
    if out.action == "alert":
        return "Команду остановки не отправлял. Монитор продолжает сбор кадров и сигналов; автоматическая отмена запрещена."
    stopped = any(
        s.name == out.action and s.ok and not s.detail.startswith("dry run")
        for s in out.steps
    )
    if stopped:
        return "Остановка подтверждена ответом принтера. Возобновление не выполнялось; причина требует проверки по сохранённым кадрам."
    return "Остановка не подтверждена. Возобновление не выполнялось; текущее безопасное состояние не установлено."


def _facts(text: str) -> list[str]:
    """One detector sentence per list item: a long paragraph is refused as a wall of text."""
    return [
        part.strip()
        for line in text.splitlines()
        for part in _SENTENCE_END.split(line)
        if part.strip()
    ]


def format_notice(text: str, out: Outcome) -> str:
    """The owner text of `owner_text` as a problem report tg's intent gate accepts."""
    attempts = [
        _attempt(s.name, s.ok, s.detail) for s in out.steps if s.name in _DONE_STEPS
    ] or [
        "<li>Получен сигнал детектора; дополнительных проверок принтера в этом сообщении нет.</li>"
    ]
    evidence = Path(out.evidence_dir)
    return (
        "<h3>Контекст</h3><p>"
        + escape(f"{out.printer}: монитор задания {out.job} получил сигнал детектора.")
        + "</p><ul>"
        + "".join(f"<li>{escape(f)}</li>" for f in _facts(text))
        + "</ul><hr/>"
        "<h3>Уже сделал</h3><ul>" + "".join(attempts) + "</ul><hr/>"
        "<h3>Сейчас делаю</h3><p>Собираю отчёт по сохранённым кадрам и результатам проверки для доставки владельцу. "
        + _recovery(out)
        + "</p><hr/>"
        "<h3>Где смотреть</h3><ul>"
        f"<li><code>{escape(str(evidence / 'finding.json'))}</code></li>"
        f"<li><code>{escape(str(evidence / 'outcome.json'))}</code></li>"
        "</ul>"
    )


def camera_photos(
    photos: list[str], evidence_dir: Path, *, copy: bool = True
) -> list[str]:
    """Copy the camera frames of one incident into `<cache>/vision/evidence/<incident>/`, the only place tg
    accepts a `--kind camera` image from; -> the copies, in order. The incident folder keeps the originals.
    `copy=False` (a tg dry run) only names the copies and writes nothing."""
    from cli.paths import cache_dir

    dest = cache_dir() / "vision" / "evidence" / evidence_dir.name
    targets = [dest / Path(p).name for p in photos]
    if copy:
        dest.mkdir(parents=True, exist_ok=True)
        for src, target in zip(photos, targets, strict=True):
            shutil.copyfile(src, target)
    return [str(t) for t in targets]


def refusal_reason(stderr: str) -> str:
    """Why tg refused, from its stderr: the first `tg: ...` / `Error: ...` line (else the first line), with the
    next line when it ends in a colon (`names a local file without attaching it:` + the path)."""
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    if not lines:
        return "no output"
    i = next((n for n, ln in enumerate(lines) if ln.startswith(("tg:", "Error:"))), 0)
    return " ".join(lines[i : i + 2]) if lines[i].endswith(":") else lines[i]


__all__ = ["camera_photos", "format_notice", "refusal_reason"]
