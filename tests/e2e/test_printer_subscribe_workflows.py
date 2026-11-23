"""Normal printer CLI stories using isolated shared-broker receipts (#784).

Printer state is loopback-only; tg-ctl performs discovery only. The explicit
agent-sub fixture retains immutable receipts without creating any real worker.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from printer_fakes import FakeMoonrakerWS, u1_ws_status

from .shared_subscription_fixture import install, rows
from .workflow_helper import agent_spawns, run_cli

SESSIONS = [
    {
        "pid": 433553,
        "sessionId": "01a12cd6-7b39-7356",
        "cwd": "/fixture",
        "title": "MODEL: Finish 3D model",
    },
    {
        "pid": 14610,
        "sessionId": "01a11af0-c495-768c",
        "cwd": "/fixture",
        "title": "FREEZE: Diagnose",
    },
]


def test_agent_subscribes_and_receives_only_its_filtered_camera_evidence(
    tmp_path: Path,
) -> None:
    """A printer observer subscribes to camera warnings, receives the selected frame once, and sees its confirmed delivery in the CLI listing."""
    env, receipt_root = install(tmp_path, SESSIONS)
    frame = tmp_path / "u1-noodle.jpg"
    frame.write_bytes(b"\xff\xd8\xff\xd9")
    sub = run_cli(
        tmp_path,
        "printer",
        "subscribe",
        "--session",
        "01a12cd6",
        "--printer",
        "u1",
        "--kinds",
        "vision_*,printer_noodle_verdict",
        "--json",
        env_extra=env,
    )
    assert sub.returncode == 0, sub.stderr
    entry = json.loads(sub.stdout)
    assert entry["new"] is True and entry["session"] == SESSIONS[0]["sessionId"]
    again = run_cli(
        tmp_path,
        "printer",
        "subscribe",
        "--session",
        "01a12cd6",
        "--printer",
        "u1",
        "--kinds",
        "printer_noodle_verdict,vision_*",
        "--note",
        "main session",
        env_extra=env,
    )
    assert again.stdout.startswith(f"updated {entry['id']}: session 01a12cd6")
    listed = run_cli(tmp_path, "printer", "subscriptions", "--json", env_extra=env)
    (row,) = json.loads(listed.stdout)
    assert (
        row["kinds"] == ["printer_noodle_verdict", "vision_*"]
        and row["note"] == "main session"
    )
    assert row["live"]["live"] is True
    delivered = run_cli(
        tmp_path,
        "printer",
        "subscriptions",
        "test",
        "u1",
        "--frame",
        str(frame),
        "--send",
        env_extra=env,
    )
    assert delivered.returncode == 0, delivered.stderr
    assert (
        "a live subscriber took it: yes; shared delivery pending: no"
        in delivered.stdout
    )
    (stored,) = rows(receipt_root)
    assert stored["recipients"] == [SESSIONS[0]["sessionId"]]
    packet = stored["packet"]
    assert packet["launch_if_vacant"] is False and packet["source"] == "3d-printer-u1"
    assert packet["observations"][0]["frames"] == [str(frame)]
    assert (
        "Open every frame" in packet["message"]
        and "do not message the user" in packet["message"]
    )
    human = run_cli(tmp_path, "printer", "subscriptions", env_extra=env)
    assert "live: yes" in human.stdout and "(1 delivered)" in human.stdout
    assert rows(receipt_root, "forbidden.jsonl") == [] and agent_spawns(tmp_path) == []


def test_unknown_session_retains_pending_delivery_until_explicit_unsubscribe(
    tmp_path: Path,
) -> None:
    """An operator targets an unavailable conversation; its delivery remains pending without fallback until the operator explicitly removes that subscription."""
    env, receipt_root = install(tmp_path, SESSIONS)
    subscribed = run_cli(
        tmp_path,
        "printer",
        "subscribe",
        "--session",
        "deadbeef",
        "--kinds",
        "vision_*",
        env_extra=env,
    )
    assert subscribed.returncode == 0, subscribed.stderr
    listed = run_cli(tmp_path, "printer", "subscriptions", env_extra=env)
    assert "ownership is unknown" in listed.stdout
    pending = run_cli(
        tmp_path, "printer", "subscriptions", "test", "u1", "--send", env_extra=env
    )
    assert (
        pending.returncode == 1
        and "a live subscriber took it: no; shared delivery pending: yes"
        in pending.stdout
    )
    (stored,) = rows(receipt_root)
    assert stored["reply"]["status"] == "pending" and stored["recipients"] == [
        "deadbeef"
    ]
    assert all(
        row["command"] != "publish" for row in rows(receipt_root, "requests.jsonl")
    )
    unmatched = run_cli(
        tmp_path,
        "printer",
        "subscriptions",
        "test",
        "u1",
        "--kind",
        "bed_off",
        env_extra=env,
    )
    assert (
        unmatched.returncode == 1
        and "no subscription matches u1 bed_off" in unmatched.stdout
    )
    gone = run_cli(
        tmp_path, "printer", "unsubscribe", "--session", "deadbeef", env_extra=env
    )
    assert gone.stdout.startswith("removed s")
    assert rows(receipt_root, "forbidden.jsonl") == []


def test_shared_help_and_usage_errors_explain_ownership(tmp_path: Path) -> None:
    """An operator reads the printer help and gets actionable shared-agent controls while unsupported private spawning flags are refused."""
    sub = run_cli(tmp_path, "printer", "subscribe", "--help")
    watch = run_cli(tmp_path, "printer", "watch", "--help")
    agent = run_cli(tmp_path, "printer", "agent", "--help")
    assert "3d printer subscribe --session 01a12cd6 --printer u1" in sub.stdout
    assert (
        "watch.agent_fallback: false" in watch.stdout
        and "watch.tg_fallback: false" in watch.stdout
    )
    assert (
        "agent-sub" in agent.stdout and "held worker stays subscribed" in agent.stdout
    )
    bad = run_cli(tmp_path, "printer", "subscribe", "--session", "x", "--spawn")
    assert bad.returncode == 2 and "unknown option --spawn" in bad.stderr


@pytest.fixture
def paused_u1(tmp_path: Path) -> Iterator[None]:
    with FakeMoonrakerWS(status=u1_ws_status("paused")).serve() as fake:
        directory = tmp_path / "xdg-config" / "3d-cli"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "printer-devices.yaml").write_text(
            f"u1:\n  adapter: moonraker\n  host: 127.0.0.1\n  port: {fake.port}\n"
            "  watch: {tg_fallback: false, pause_without_agent: 'off'}\n"
        )
        yield


def test_watch_under_pytest_never_contacts_the_real_shared_broker(
    tmp_path: Path, paused_u1: None
) -> None:
    """A test starts a printer watch without explicit fixture opt-in; the CLI refuses before contacting the shared broker or creating a worker."""
    result = run_cli(
        tmp_path,
        "printer",
        "watch",
        "u1",
        "--duration",
        "3",
        "--heartbeat",
        str(tmp_path / "hb.json"),
    )
    assert result.returncode == 0, result.stderr[-2000:]
    events = [
        json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")
    ]
    assert any(
        event["kind"] == "state" and event["severity"] == "warning" for event in events
    )
    assert "refused under a test" in result.stderr
    assert agent_spawns(tmp_path) == []


def test_opted_in_fixture_only_submits_to_shared_authority_and_leaves_no_private_worker(
    tmp_path: Path, paused_u1: None
) -> None:
    """An isolated opted-in watch reports a printer fault through the configured shared authority and exits without any private worker process."""
    env, receipt_root = install(tmp_path, [], repair_status="pending")
    result = run_cli(
        tmp_path,
        "printer",
        "watch",
        "u1",
        "--duration",
        "3",
        "--heartbeat",
        str(tmp_path / "hb.json"),
        env_extra=env,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    events = rows(receipt_root)
    assert events and all(row["packet"]["source"] == "3d-printer-u1" for row in events)
    assert any(
        row["packet"]["kind"] == "printer-repair"
        and row["reply"]["status"] == "pending"
        for row in events
    )
    assert rows(receipt_root, "forbidden.jsonl") == [] and agent_spawns(tmp_path) == []
    profile_path = (
        tmp_path / "xdg-config/agent-tools/subscriptions/profiles/3d-printer-u1.json"
    )
    profile = json.loads(profile_path.read_text())
    assert profile["argv"][1:3] == ["--session-dir", "{launch_dir}/sessions"]
    assert "--append-system-prompt" in profile["argv"] and not any(
        "event-file" in arg for arg in profile["argv"]
    )


def test_managed_read_only_observer_policy_never_publishes_a_replacement(
    tmp_path: Path, paused_u1: None
) -> None:
    """A managed observer sees a printer fault with fallback disabled; its selected delivery stays under the existing read-only policy and never starts a repair worker."""
    path = tmp_path / "xdg-config/3d-cli/printer-devices.yaml"
    path.write_text(
        path.read_text().replace(
            "tg_fallback: false", "agent_fallback: false, tg_fallback: false"
        )
    )
    env, receipt_root = install(tmp_path, [])
    result = run_cli(
        tmp_path, "printer", "watch", "u1", "--duration", "3", env_extra=env
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert not any(
        row["command"] == "publish" for row in rows(receipt_root, "requests.jsonl")
    )
    assert rows(receipt_root, "forbidden.jsonl") == []


def test_agent_stop_and_handoff_refuse_under_pytest_before_mutating_state(
    tmp_path: Path,
) -> None:
    """An unapproved test attempts stop and handoff commands; both refuse before changing a real subscription or process."""
    state = tmp_path / "xdg-state/3d-cli/printer-subscriptions.json"
    state.parent.mkdir(parents=True)
    body = json.dumps({"subscriptions": {}, "agents": {"u1": {"last_ts": "original"}}})
    state.write_text(body)
    for command in [("stop", "u1"), ("handoff", "u1", "--summary", "false alarm")]:
        result = run_cli(tmp_path, "printer", "agent", *command)
        assert result.returncode != 0 and "Traceback" not in result.stderr
        assert "refused under a test" in result.stderr
    assert state.read_text() == body and agent_spawns(tmp_path) == []


def test_explicit_retirement_reports_held_without_stopping_any_process(
    tmp_path: Path,
) -> None:
    """An operator asks to retire a worker that the shared broker holds; the CLI reports that outcome and preserves the worker."""
    env, receipt_root = install(tmp_path, [])
    result = run_cli(tmp_path, "printer", "agent", "stop", "u1", env_extra=env)
    assert result.returncode == 1 and "retirement held" in result.stdout
    assert [row["command"] for row in rows(receipt_root, "requests.jsonl")] == [
        "retire"
    ]
    assert rows(receipt_root, "forbidden.jsonl") == []
