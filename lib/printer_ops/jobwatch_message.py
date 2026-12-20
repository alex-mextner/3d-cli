"""Structured Telegram incident reports using recorded results, never invented actions."""

from __future__ import annotations

from html import escape
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from printer_ops.jobwatch_actions import Outcome


def format_notice(text: str, out: Outcome) -> str:
    attempts = []
    for s in out.steps:
        if s.name in ("evidence_files", "pause", "klippy_evidence"):
            result = "успешно" if s.ok else "не выполнено"
            attempts.append(
                f"<li>Проверил результат этапа {escape(s.name)}; результат — {result}: {escape(s.detail)}</li>"
            )
    if not attempts:
        attempts.append(
            "<li>Получен сигнал детектора; дополнительных проверок принтера в этом сообщении нет.</li>"
        )
    paused = any(
        s.name == "pause" and s.ok and not s.detail.startswith("dry run")
        for s in out.steps
    )
    if out.action == "alert":
        recovery = "Команду остановки не отправлял. Монитор продолжает сбор кадров и сигналов; автоматическая отмена запрещена."
    elif paused:
        recovery = "Пауза подтверждена ответом принтера. Возобновление не выполнялось; причина требует проверки по сохранённым кадрам."
    else:
        recovery = "Пауза не подтверждена. Возобновление не выполнялось; текущее безопасное состояние не установлено."
    return (
        "<h3>Контекст</h3><p>" + escape(text).replace("\n", "</p><p>") + "</p><hr/>"
        "<h3>Уже сделал</h3><ul>" + "".join(attempts) + "</ul><hr/>"
        "<h3>Сейчас делаю</h3><p>Собираю отчёт по сохранённым кадрам и результатам проверки для доставки владельцу. "
        + recovery
        + "</p><hr/>"
        "<h3>Данные проверки</h3><p>Evidence: "
        + escape(out.evidence_dir)
        + "/finding.json</p>"
    )
