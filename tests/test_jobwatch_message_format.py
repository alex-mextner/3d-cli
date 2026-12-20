"""Messages must explain actual attempts and recovery, without inventing printer actions."""

from pathlib import Path
from printer_ops.jobwatch_actions import Outcome


def test_pause_notice_has_actual_results_and_html_escaping(tmp_path: Path):
    from printer_ops.jobwatch_message import format_notice

    out = Outcome("u1", "part<&>.gcode", "pause", False, [], str(tmp_path))
    out.add("evidence_files", True, str(tmp_path))
    out.add("pause", True, "sent; the printer is now paused")
    text = format_notice("u1: тревога <unverified>", out)
    assert "<h3>" in text and "<hr" in text
    assert "Уже сделал" in text and "Сейчас" in text
    assert "sent; the printer is now paused" in text
    assert "&lt;unverified&gt;" in text and "<unverified>" not in text
    assert "Возобновление не выполнялось" in text


def test_alert_does_not_claim_pause_or_retry(tmp_path: Path):
    from printer_ops.jobwatch_message import format_notice

    out = Outcome("u1", "part.gcode", "alert", False, [], str(tmp_path))
    out.add("evidence_files", True, str(tmp_path))
    text = format_notice("камера не даёт надёжной оценки", out)
    assert "Команду остановки не отправлял" in text
    assert "Пауза подтверждена" not in text


def test_pause_failure_stays_unconfirmed(tmp_path: Path):
    from printer_ops.jobwatch_message import format_notice

    out = Outcome("u1", "part.gcode", "pause", False, [], str(tmp_path))
    out.add("pause", False, "read failed; no command sent")
    text = format_notice("проверка", out)
    assert "не подтверждена" in text.lower()
    assert "read failed; no command sent" in text


def test_detached_monitor_uses_explicit_telegram_topic(tmp_path):
    from types import SimpleNamespace
    from printer_ops.jobwatch_actions import Responder

    sent = []

    def runner(argv, **kwargs):
        sent.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    r = Responder(
        None,
        SimpleNamespace(printer="u1", filename="x.gcode"),
        out_dir=tmp_path,
        runner=runner,
        tg_binary="tg",
        telegram_topic=123,
    )
    out = Outcome("u1", "x.gcode", "alert", False, [], str(tmp_path))
    out.add("evidence_files", True, "frame saved")
    r.message("camera unavailable", None, out)
    assert sent[0][sent[0].index("--topic") + 1] == "123"
