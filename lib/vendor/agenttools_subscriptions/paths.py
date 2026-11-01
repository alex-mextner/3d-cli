"""Where agent-sub keeps its files (XDG, overridable for tests and nested sessions)."""

from __future__ import annotations

import os
from pathlib import Path

APP = "agent-sub"
ENV_CONFIG = "AGENT_SUB_CONFIG_DIR"
ENV_STATE = "AGENT_SUB_STATE_DIR"


def _xdg(var: str, fallback: str) -> Path:
    base = os.environ.get(var)
    return Path(base) if base else Path.home() / fallback


def config_dir() -> Path:
    """``$AGENT_SUB_CONFIG_DIR`` or ``$XDG_CONFIG_HOME/agent-sub``."""
    override = os.environ.get(ENV_CONFIG)
    return Path(override) if override else _xdg("XDG_CONFIG_HOME", ".config") / APP


def state_dir() -> Path:
    """``$AGENT_SUB_STATE_DIR`` or ``$XDG_STATE_HOME/agent-sub``."""
    override = os.environ.get(ENV_STATE)
    return Path(override) if override else _xdg("XDG_STATE_HOME", ".local/state") / APP


def registry_path() -> Path:
    return config_dir() / "subscriptions.json"


def topics_path() -> Path:
    return config_dir() / "topics.json"


def state_path() -> Path:
    return state_dir() / "state.json"


def queue_dir() -> Path:
    return state_dir() / "queue"


def agents_dir() -> Path:
    return state_dir() / "agents"


def kill_switch_path() -> Path:
    return state_dir() / "DISABLED"


def kill_switch_on() -> bool:
    """The kill switch: ``$AGENT_SUB_DISABLED=1`` or a ``DISABLED`` file in the state dir."""
    return os.environ.get("AGENT_SUB_DISABLED") == "1" or kill_switch_path().exists()
