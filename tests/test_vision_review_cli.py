"""Saved-frame OMP reviews are reproducible and never create a live printer adapter."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from test_vision_review_contract import Backend
from test_vision_review_runtime import archive


def test_public_cli_reviews_archive_without_actuator(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    from commands import printer
    from printer_ops import vision_review_cli

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("historical review must not instantiate a printer adapter")

    monkeypatch.setattr("printer_ops.make_adapter", forbidden)
    monkeypatch.setattr("ai.backends.OmpBackend", lambda **_kwargs: Backend("UNRESOLVED"))
    event = archive(tmp_path)
    assert printer._cmd_vision(["review", event.data["replay_dir"], "--model", "anthropic/claude-sonnet-5-5",
                                "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    request = json.loads(Path(report["request"]).read_text())
    result = json.loads(Path(report["result"]).read_text())
    assert request["mode"] == "historical" and request["job"] is None
    assert result["decision"]["verdict"] == "UNRESOLVED"
    assert result["hardware_commands_sent"] is False
    assert Path(report["native_events"]).is_file()
    assert vision_review_cli is not None


def test_legacy_annotated_input_is_never_mislabeled_raw(tmp_path: Path, capsys: Any) -> None:
    from printer_ops.vision_review_cli import run

    frame = tmp_path / "k1se-20261117T225644Z-vision_spaghetti_vetoed.jpg"
    frame.write_bytes(b"original historical annotated image")
    assert run(["--annotated-frame", str(frame), "--printer", "k1se", "--filename", "historical.gcode",
                "--output", str(tmp_path / "reviews"), "--model", "anthropic/claude-sonnet-5-5", "--json"],
               backend=Backend()) == 0
    report = json.loads(capsys.readouterr().out)
    request = json.loads(Path(report["request"]).read_text())
    assert request["mode"] == "historical" and request["job"] is None
    assert request["frames"][0]["kind"] == "annotated_only"
    assert request["frames"][0]["context"]["file"] == "historical.gcode"
    assert "raw_unavailable" in request["frames"][0]["context"]


@pytest.fixture(autouse=True)
def mocked_storage_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    """These unit tests check receipts and lifecycle; real storage flush is exercised by native replay."""
    monkeypatch.setattr("os.fsync", lambda _fd: None)
