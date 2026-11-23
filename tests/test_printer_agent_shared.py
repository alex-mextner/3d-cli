"""The printer wrapper delegates ownership and keeps admission separate from delivery."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from errors import ThreeDError
from printer_ops.agent_subscriptions import Receipt, source_for
from printer_ops.subscriptions import DeliveryState
from printer_ops.watch import Event


def receipt(status: str = "delivered") -> Receipt:
    return Receipt(status, True, source_for("u1"), "event-1", "a" * 64, {})


class Broker:
    def __init__(self) -> None:
        self.response = receipt()
        self.calls: list[tuple[str, Any]] = []
        self.current: dict[str, Any] = {
            "protocol_version": 1,
            "source": source_for("u1"),
            "owned": {
                "state": "present",
                "owned": True,
                "endpoint": {
                    "session_id": "session-one",
                    "pid": 42,
                    "instance_id": "instance-one",
                },
            },
        }
        self.retirement: dict[str, Any] = {
            "protocol_version": 1,
            "source": source_for("u1"),
            "status": "held",
            "reason": "busy",
        }

    def publish(
        self, printer: str, events: list[Event], message: str, **kwargs: Any
    ) -> Receipt:
        self.calls.append(("publish", (printer, events, message, kwargs)))
        return self.response

    def deliver(
        self, printer: str, events: list[Event], message: str, **kwargs: Any
    ) -> Receipt:
        self.calls.append(("deliver", (printer, events, message, kwargs)))
        return self.response

    def status(self, printer: str, event_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("status", (printer, event_id)))
        return self.current

    def retire(self, printer: str) -> dict[str, Any]:
        self.calls.append(("retire", printer))
        return self.retirement


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DeliveryState:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    return DeliveryState(tmp_path / "delivery.json")


def anomaly() -> Event:
    return Event(
        "u1", "printer_paused", "warning", "paused", key="u1:pause:1", ts=100.0
    )


def test_pending_receipt_is_not_success_and_delivery_resets_error_streak(
    state: DeliveryState,
) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    agents = PrinterAgents(broker=broker, state=state, clock=lambda: 200.0)
    agents.record_error("u1", "previous delivery failed")
    broker.response = receipt("pending")
    assert "pending" in agents.deliver("u1", [anomaly()])
    assert state.agent("u1")["consecutive_errors"] == 1
    assert "last_ts" not in state.agent("u1")
    assert agents.last_receipt("u1") is broker.response
    broker.response = receipt("delivered")
    assert "delivered" in agents.deliver("u1", [anomaly()])
    assert state.agent("u1")["consecutive_errors"] == 0
    assert state.agent("u1")["last_kinds"] == ["printer_paused"]
    assert [kind for kind, _ in broker.calls] == ["publish", "publish"]


def test_domain_coordinator_injection_owns_publish(state: DeliveryState) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    calls: list[tuple[str, list[Event], str]] = []

    def deliver(printer: str, events: list[Event], text: str) -> Receipt:
        calls.append((printer, events, text))
        return receipt("pending")

    agents = PrinterAgents(broker=broker, state=state, deliver_fn=deliver)
    agents.deliver("u1", [anomaly()])
    assert len(calls) == 1
    assert broker.calls == []


@pytest.mark.parametrize(
    "owned",
    [
        None,
        {"state": "unknown", "owned": True},
        {"state": "present", "owned": False, "endpoint": {"session_id": "foreign"}},
        {
            "state": "present",
            "owned": True,
            "endpoint": {"session_id": "missing-incarnation"},
        },
    ],
)
def test_host_requires_fresh_exact_owned_endpoint(
    state: DeliveryState, owned: Any
) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    broker.current["owned"] = owned
    agents = PrinterAgents(broker=broker, state=state)
    assert agents.host("u1", [{"cwd": "guessed", "sessionId": "foreign"}]) is None
    assert not agents.running("u1")


def test_host_maps_native_identity_without_census(state: DeliveryState) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    got = PrinterAgents(broker=broker, state=state).host("u1")
    assert got is not None
    assert got["sessionId"] == "session-one"
    assert got["instance_id"] == "instance-one"
    assert [kind for kind, _ in broker.calls] == ["status"]


def test_stop_respects_shared_held_result(state: DeliveryState) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    agents = PrinterAgents(broker=broker, state=state)
    assert not agents.stop("u1")
    assert "stopped" not in state.agent("u1")
    broker.retirement = {
        "protocol_version": 1,
        "source": source_for("u1"),
        "status": "retired",
    }
    assert agents.stop("u1")
    assert state.agent("u1")["stopped"]
    assert [kind for kind, _ in broker.calls] == ["retire", "retire"]


@pytest.mark.parametrize("source", [None, source_for("k1se")])
def test_stop_rejects_unscoped_or_other_printer_retirement(
    state: DeliveryState, source: str | None
) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    broker.retirement = {
        "protocol_version": 1,
        "source": source,
        "status": "retired",
    }
    assert not PrinterAgents(broker=broker, state=state).stop("u1")
    assert "stopped" not in state.agent("u1")
    assert "shared_retirement" not in state.agent("u1")


def test_handoff_uses_delivery_only_broker_without_lifecycle_methods(
    state: DeliveryState,
) -> None:
    from printer_ops.printer_agent_shared import request_handoff

    full = Broker()

    class DeliveryOnly:
        def status(self, printer: str, event_id: str | None = None) -> dict[str, Any]:
            return full.status(printer, event_id)

        def deliver(
            self,
            printer: str,
            events: list[Event],
            message: str,
            *,
            recipients: Sequence[str],
            purpose: str = "observer",
        ) -> Receipt:
            return full.deliver(
                printer, events, message, recipients=recipients, purpose=purpose
            )

    assert request_handoff(
        "u1",
        {"sessionId": "subscriber-one"},
        broker=DeliveryOnly(),
        state=state,
        clock=lambda: 200.0,
    )
    assert [kind for kind, _ in full.calls] == ["status", "deliver"]


def test_handoff_pending_retries_identical_event_and_never_retires(
    state: DeliveryState,
) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    broker.response = receipt("pending")
    now = [200.0]
    agents = PrinterAgents(broker=broker, state=state, clock=lambda: now[0])
    target = {"sessionId": "subscriber-one", "pid": 7, "title": "human task"}
    assert not agents.request_handoff("u1", target)
    now[0] = 999.0
    target["title"] = "updated title"
    broker.response = receipt("delivered")
    assert agents.request_handoff("u1", target)
    calls = [args for kind, args in broker.calls if kind == "deliver"]
    assert calls[0] == calls[1]
    assert calls[0][3]["recipients"] == ["session-one"]
    assert not agents.request_handoff("u1", target)
    assert len([1 for kind, _ in broker.calls if kind == "deliver"]) == 2
    assert all(kind != "retire" for kind, _ in broker.calls)


def test_default_real_launch_is_refused_under_test_before_creating_profile(
    state: DeliveryState,
) -> None:
    from printer_ops.printer_agent import SpawnRefused
    from printer_ops.printer_agent_shared import PrinterAgents

    with pytest.raises(SpawnRefused):
        PrinterAgents(state=state).deliver("u1", [anomaly()])
    assert not (state.path.parent / "config" / "agent-tools").exists()


def test_handoff_identity_survives_corrupt_reporting_state(
    state: DeliveryState,
) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    broker.response = receipt("pending")
    first = PrinterAgents(broker=broker, state=state, clock=lambda: 200.0)
    assert not first.request_handoff("u1", {"sessionId": "subscriber-one"})
    state.path.write_text("{broken-report")
    resumed = PrinterAgents(broker=broker, state=state, clock=lambda: 900.0)
    assert not resumed.request_handoff("u1", {"sessionId": "subscriber-one"})
    calls = [args for kind, args in broker.calls if kind == "deliver"]
    assert calls[0] == calls[1]


def test_dry_run_only_records_domain_state(state: DeliveryState) -> None:
    from printer_ops.printer_agent_shared import PrinterAgents

    broker = Broker()
    agents = PrinterAgents(broker=broker, state=state, clock=lambda: 200.0)
    agents.record_dry_run("u1", [anomaly()])
    agents.record_dry_run("u1", [anomaly()])
    assert state.agent("u1")["dry_run_events"] == 2
    assert broker.calls == []
    assert not (state.path.parent / "config" / "agent-tools").exists()


def test_profile_is_idle_private_and_custom_bytes_remain_untouched(
    state: DeliveryState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from printer_ops import agent_profile

    tools = state.path.parent / "bin"
    tools.mkdir()
    for tool in ("omp", "tmux", "tg-ctl"):
        path = tools / tool
        path.write_text("#!/bin/sh\nexit 1\n")
        path.chmod(0o700)
    monkeypatch.setattr(agent_profile, "find_tool", lambda name: str(tools / name))
    path = agent_profile.ensure_shared_profile("u1")
    assert path.stat().st_mode & 0o777 == 0o600
    data = json.loads(path.read_text())
    assert data["source"] == source_for("u1")
    assert data["argv"][:3] == [
        str(tools / "omp"),
        "--session-dir",
        "{launch_dir}/sessions",
    ]
    assert "--append-system-prompt" in data["argv"]
    assert all("event_file" not in arg for arg in data["argv"])
    assert "-p" not in data["argv"]
    data["startup_timeout_seconds"] = 77
    custom = json.dumps(data, indent=4) + "\n"
    path.write_text(custom)
    agent_profile.ensure_shared_profile("u1")
    assert path.read_text() == custom


@pytest.mark.parametrize("bad", ["source", "mode", "symlink"])
def test_profile_refuses_untrusted_existing_file_without_overwriting(
    state: DeliveryState,
    bad: str,
) -> None:
    from printer_ops import agent_profile

    path = (
        state.path.parent
        / "config"
        / "agent-tools"
        / "subscriptions"
        / "profiles"
        / (source_for("u1") + ".json")
    )
    path.parent.mkdir(parents=True)
    value = {
        "schema_version": 1,
        "source": "other" if bad == "source" else source_for("u1"),
        "argv": ["/not-executed/omp"],
        "cwd": "{launch_dir}",
    }
    target = path.with_suffix(".target") if bad == "symlink" else path
    target.write_text(json.dumps(value))
    target.chmod(0o644 if bad == "mode" else 0o600)
    if bad == "symlink":
        path.symlink_to(target)
    before = target.read_bytes()
    with pytest.raises(ThreeDError):
        agent_profile.ensure_shared_profile("u1")
    assert target.read_bytes() == before
