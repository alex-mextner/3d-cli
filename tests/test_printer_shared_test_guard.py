"""Opted-in process fixtures still cannot reach production broker namespaces."""

from __future__ import annotations

from pathlib import Path

import pytest

from printer_ops import printer_agent
from printer_ops.agent_coordinator import PrinterBroker
from printer_ops.agent_subscriptions import AgentSubscriptions, BrokerReceiptError


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    production = tmp_path / "owner"
    default = production / ".local" / "state" / "3d-cli" / "printer-agents"
    monkeypatch.setattr(printer_agent, "_default_agents_root", lambda: default)
    monkeypatch.setenv(printer_agent.ALLOW_UNDER_TEST_ENV, "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "fixture-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "fixture-state"))
    monkeypatch.setenv("TG_CTL_CONFIG_DIR", str(tmp_path / "fixture-tg"))
    return production


@pytest.mark.parametrize("name", ["XDG_CONFIG_HOME", "TG_CTL_CONFIG_DIR"])
def test_override_requires_explicit_shared_authority_scopes(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.delenv(name)
    with pytest.raises(BrokerReceiptError, match=name):
        AgentSubscriptions().guard()


@pytest.mark.parametrize("name", ["XDG_CONFIG_HOME", "TG_CTL_CONFIG_DIR"])
def test_override_refuses_production_scope_even_through_a_symlink(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    target = isolated / ".config"
    target.mkdir(parents=True)
    alias = tmp_path / "production-alias"
    alias.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv(name, str(alias))
    with pytest.raises(BrokerReceiptError, match=name):
        AgentSubscriptions().guard()


def test_real_watch_checks_shared_namespace_before_starting_any_thread(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TG_CTL_CONFIG_DIR")
    broker = PrinterBroker(runner=lambda *_a, **_kw: None)
    with pytest.raises(BrokerReceiptError, match="TG_CTL_CONFIG_DIR"):
        broker.start(lambda _: None)
    assert broker._retry is None and broker.watches == {}


def test_explicit_private_namespace_allows_only_guard_evaluation(
    isolated: Path,
) -> None:
    AgentSubscriptions().guard()
