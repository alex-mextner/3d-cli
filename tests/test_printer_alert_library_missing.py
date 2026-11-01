"""A printer alert is never lost to a library that cannot be loaded (Refs #703).

The printer alert chain is built on the vendored agent-tools `agenttools_subscriptions`
(`lib/vendor`, loaded by `cli.agenttools_loader`). When that import fails — a missing directory, a
damaged file — importing `printer_ops` must still work, the subscription sink must report
`subscriber_unreachable` instead of raising into the watch loop, and the alert must reach the user
through the `tg` fallback. The end-to-end case runs in a child process because the base classes of
`printer_ops` are chosen when the modules are first imported.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from cli import agenttools_loader
from cli.agenttools_loader import PACKAGE, SubscriptionsUnavailable, load_subscriptions

LIB = Path(agenttools_loader.__file__).resolve().parent.parent

CHILD = r"""
import json, subprocess, sys
sys.modules["agenttools_subscriptions"] = None   # `import` of it raises: as for a missing or unreadable package
from printer_ops import agentsub
from printer_ops.watch import WARNING, Event
from printer_ops.watch_sinks import Dispatcher

SETTINGS = {"sinks": {"exec": [], "steer": [], "tg_fallback": True, "stdout": False}, "pause_policy": "off",
            "agent_ack_s": 90.0, "agent_fallback": True, "message_cooldown_s": 600.0, "min_severity": "info",
            "dedup_s": 0.0}
sent = []

def fake_tg(cmd, **kw):
    sent.append(cmd)
    return subprocess.CompletedProcess(cmd, 0, "OK", "")

d = Dispatcher(dedup_s=0)
d.add_settings("u1", SETTINGS)
d.routes["tg"].sink.runner = fake_tg
event = Event("u1", "vision_spaghetti", WARNING, "u1: possible spaghetti on camera", {"p": 0.83}, key="k", ts=1.0)
taken = d.process([event])
print(json.dumps({"unavailable": agentsub.UNAVAILABLE, "taken": [e.kind for e in taken], "tg": sent,
                  "stats": d.stats()}))
"""


def run_child(tmp_path: Path) -> dict[str, object]:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": str(LIB),
           "XDG_CONFIG_HOME": str(tmp_path / "config"), "XDG_STATE_HOME": str(tmp_path / "state"),
           "XDG_CACHE_HOME": str(tmp_path / "cache"), "XDG_DATA_HOME": str(tmp_path / "data"),
           "PYTEST_CURRENT_TEST": "child"}   # the real `tg` is refused even if a sink were built with the default runner
    done = subprocess.run([sys.executable, "-c", CHILD], env=env, text=True, capture_output=True, timeout=60,
                          cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    return {"out": json.loads(done.stdout.strip().splitlines()[-1]), "err": done.stderr}


def test_without_the_library_the_alert_reaches_the_user_through_the_tg_fallback(tmp_path: Path) -> None:
    got = run_child(tmp_path)
    out = got["out"]
    assert isinstance(out, dict)
    assert out["unavailable"] and "agenttools_subscriptions" in out["unavailable"]
    assert out["taken"] == [], "no agent exists without the library"
    (call,) = out["tg"]
    assert call[0] == "tg" and "spaghetti" in call[-1], call
    stats = out["stats"]
    assert "subscriber_unreachable" in stats["subscriptions"]["last_error"]
    assert stats["tg"]["delivered"] == 1
    assert "subscriber_unreachable" in str(got["err"])
    assert not (tmp_path / "state").exists(), "no delivery state without the library"


@pytest.fixture()
def clean_modules() -> Iterator[None]:
    """Hide the already imported library so `load_subscriptions` imports from the directory under test."""
    saved = {n: m for n, m in sys.modules.items() if n == PACKAGE or n.startswith(f"{PACKAGE}.")}
    path = list(sys.path)
    for name in saved:
        del sys.modules[name]
    yield
    for name in [n for n in sys.modules if n == PACKAGE or n.startswith(f"{PACKAGE}.")]:
        del sys.modules[name]
    sys.modules.update(saved)
    sys.path[:] = path


def test_a_missing_vendor_directory_is_one_clear_error(tmp_path: Path, clean_modules: None) -> None:
    with pytest.raises(SubscriptionsUnavailable, match="sync_agenttools_subscriptions"):
        load_subscriptions(tmp_path)


def test_a_damaged_vendored_file_is_one_clear_error_and_leaves_nothing_half_imported(
    tmp_path: Path, clean_modules: None
) -> None:
    pkg = tmp_path / PACKAGE
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from .fsutil import flock\n", encoding="utf-8")
    (pkg / "fsutil.py").write_text("def flock(:\n", encoding="utf-8")   # truncated mid-sync
    with pytest.raises(SubscriptionsUnavailable, match="SyntaxError"):
        load_subscriptions(tmp_path)
    assert not [n for n in sys.modules if n == PACKAGE or n.startswith(f"{PACKAGE}.")]


def test_the_real_vendored_library_loads(clean_modules: None) -> None:
    lib = load_subscriptions()
    assert lib.__file__ and Path(lib.__file__).resolve().parent == agenttools_loader.VENDOR_DIR / PACKAGE
    assert hasattr(lib, "AgentSpawner") and hasattr(lib, "DeliveryState") and hasattr(lib, "Registry")
