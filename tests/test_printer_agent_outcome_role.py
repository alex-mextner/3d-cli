"""The temporary agent receives operational pause facts independently of visual triage."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from printer_ops import printer_agent
from printer_ops.printer_agent import agent_dir
from printer_ops.watch import Event
from test_printer_subscribe import Fake, agents


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CONFIG", "STATE", "CACHE", "DATA"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    ("outcome", "detail"),
    [
        ("paused", "watcher confirmed the print is paused"),
        ("pause_unverified", "watcher requested pause but confirmation is missing"),
        ("failed", "watcher could not pause the print"),
    ],
)
@pytest.mark.parametrize("embedded", [False, True])
def test_started_agent_receives_pause_fact_and_local_reporting_instruction(
    isolated: Path, outcome: str, detail: str, embedded: bool,
) -> None:
    runner = Fake()
    event = Event(
        "k1se", "vision_spaghetti" if embedded else "auto_pause", "critical", detail,
        {"auto_pause": {"outcome": outcome}} if embedded else {"outcome": outcome},
    )
    agents(runner).start("k1se", [event])

    (command,) = runner.news()
    role_index = command.index("--append-system-prompt")
    role = Path(command[role_index + 1]).read_text()
    opening = command[role_index + 2]
    assert f'"outcome":"{outcome}"' in opening
    assert detail in opening
    assert "User-facing local sessions report here" in role
    assert "even if the visual finding is a false alarm" in role
    assert "False alarm without an automatic pause outcome" in role
    assert "This grants no additional messaging or printer permissions" in role
    assert "never resume or cancel automatically" in role
    assert all(call[0] == "tmux" for call in runner.calls)


def test_start_keeps_existing_unique_frame_order_and_skips_missing_files(
    isolated: Path,
) -> None:
    first, second = isolated / "raw.jpg", isolated / "marked.jpg"
    first.write_bytes(b"raw")
    second.write_bytes(b"marked")
    event = Event("k1se", "vision_spaghetti", "warning", "check frame", {
        "frame": str(first), "frames": [str(second), str(first), str(isolated / "missing.jpg")],
    })
    runner = Fake()
    agents(runner).start("k1se", [event, event])
    (command,) = runner.news()
    assert [item for item in command if item.startswith("@")] == [f"@{first}", f"@{second}"]


def test_list_retains_unknown_live_state_and_error_details(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    runner = Fake()
    agent = agents(runner)
    agent.start("k1se", [Event("k1se", "printer_paused", "warning", "paused", {})])
    agent.record_error("k1se", "bridge unavailable")
    agent.record_error("k1se", "bridge unavailable")
    monkeypatch.setattr(printer_agent, "PrinterAgents", lambda: agent)

    def unavailable() -> list[dict[str, Any]]:
        raise RuntimeError("bridge unavailable")

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("unknown session data must not trigger another live lookup per printer")

    monkeypatch.setattr(agent.live, "sessions", unavailable)
    monkeypatch.setattr(agent, "host", unexpected)
    capsys.readouterr()
    assert printer_agent.cmd_list(["--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["printer"] == "k1se" and row["running"] is True
    assert row["live"] is None and row["pid"] is None
    assert row["state"]["last_error"] == "bridge unavailable"
    assert printer_agent.cmd_list([]) == 0
    output = capsys.readouterr().out
    assert "omp-live unknown" in output and "(2 in a row)" in output
    assert str(agent_dir("k1se")) in output
