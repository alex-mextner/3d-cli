"""Cross-process printer delivery through the installed CLI boundary (#784).

The 3d caller owns filters and pre-admission intent; worker supervision and native
receipt fencing are exercised in agent-tools/tg-cli. These normal bin/3d tests
use an isolated executable broker fixture, never real tmux, systemd or models.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .shared_subscription_fixture import install, rows
from .workflow_helper import agent_spawns, run_cli

SESSION: dict[str, Any] = {
    "pid": 42,
    "sessionId": "fixture-exact-conversation",
    "title": "fixture",
    "cwd": "/fixture",
}


def subscribe(
    tmp_path: Path, env: dict[str, str], session: str = SESSION["sessionId"]
) -> None:
    result = run_cli(
        tmp_path,
        "printer",
        "subscribe",
        "--session",
        session,
        "--printer",
        "u1",
        env_extra=env,
    )
    assert result.returncode == 0, result.stderr


def test_lost_reply_reconciles_the_same_durable_event_without_duplicate_delivery(
    tmp_path: Path,
) -> None:
    """A delivery reply is lost after durable admission; the next CLI observation reconciles the original event without sending the printer evidence twice."""
    env, root = install(tmp_path, [SESSION], lose_first_reply=True)
    subscribe(tmp_path, env)
    result = run_cli(
        tmp_path, "printer", "subscriptions", "test", "u1", "--send", env_extra=env
    )
    assert result.returncode == 0, result.stderr
    assert "shared delivery pending: no" in result.stdout
    (event,) = rows(root)
    requests = rows(root, "requests.jsonl")
    assert len([row for row in requests if row["command"] == "deliver"]) == 1
    reconciled = [
        row
        for row in requests
        if row["command"] == "status" and "--event-id" in row["argv"]
    ]
    assert len(reconciled) == 1 and event["packet"]["event_id"] in reconciled[0]["argv"]
    outbox = tmp_path / "xdg-state/3d-cli/agent-subscriptions/outbox"
    assert not list(outbox.rglob("*.json"))
    assert rows(root, "forbidden.jsonl") == [] and agent_spawns(tmp_path) == []


def test_pending_admission_remains_durable_after_the_cli_exits(tmp_path: Path) -> None:
    """An unavailable selected conversation keeps its event in the shared spool after the CLI exits, and a read-only listing neither repeats delivery nor claims success."""
    env, root = install(tmp_path, [SESSION])
    subscribe(tmp_path, env, "unknown-exact-conversation")
    result = run_cli(
        tmp_path, "printer", "subscriptions", "test", "u1", "--send", env_extra=env
    )
    assert result.returncode == 1 and "shared delivery pending: yes" in result.stdout
    (event,) = rows(root)
    assert event["reply"]["durable"] is True and event["reply"]["status"] == "pending"
    inspected = run_cli(tmp_path, "printer", "subscriptions", "--json", env_extra=env)
    assert inspected.returncode == 0, inspected.stderr
    (subscription,) = json.loads(inspected.stdout)
    assert (
        not subscription["state"].get("last_ts")
        and subscription["live"]["live"] is None
    )
    assert (
        len(rows(root)) == 1
    )  # inspection never retries the delivery or creates another event
    assert rows(root, "forbidden.jsonl") == []


def test_created_profile_is_idle_private_and_a_custom_profile_is_preserved(
    tmp_path: Path,
) -> None:
    """An operator sends a first printer observation, gets a private idle launch profile, and keeps later custom profile settings across subsequent sends."""
    env, root = install(tmp_path, [SESSION])
    subscribe(tmp_path, env)
    result = run_cli(
        tmp_path, "printer", "subscriptions", "test", "u1", "--send", env_extra=env
    )
    assert result.returncode == 0, result.stderr
    path = tmp_path / "xdg-config/agent-tools/subscriptions/profiles/3d-printer-u1.json"
    profile = json.loads(path.read_text())
    assert path.stat().st_mode & 0o777 == 0o600
    assert profile["argv"][1:3] == ["--session-dir", "{launch_dir}/sessions"]
    assert "--append-system-prompt" in profile["argv"] and len(profile["argv"]) == 5
    brief = Path(profile["argv"][-1])
    assert brief.stat().st_mode & 0o777 == 0o600 and "Start idle." in brief.read_text()
    profile["startup_timeout_seconds"] = 77
    custom = json.dumps(profile, indent=4) + "\n"
    path.write_text(custom)
    second = run_cli(
        tmp_path, "printer", "subscriptions", "test", "u1", "--send", env_extra=env
    )
    assert second.returncode == 0, second.stderr
    assert path.read_text() == custom
    assert rows(root, "forbidden.jsonl") == [] and agent_spawns(tmp_path) == []
