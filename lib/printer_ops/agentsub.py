"""agentsub.py — the vendored agent-tools subscription library as the printer alert chain uses it.

WHAT: the base classes and helpers `printer_ops` builds on: `OmpLiveBase` (omp-live status/send with receipt),
  `RegistryBase` + `EntryCodecBase` (the locked subscriber file), `DeliveryStateBase` (locked delivery state),
  `AgentSpawnerBase` (omp in tmux with restart limit), `flock`, `atomic_write`, `iso`, `consecutive_failures`.
  The mechanics live in agent-tools (`lib/vendor/agenttools_subscriptions`, see
  `scripts/sync_agenttools_subscriptions.py`); what stays in `printer_ops` is everything about printers: the
  entry fields, matching, message texts, the tg limiter, the temporary agent's role.

WHY THE STAND-INS: an alert must never be lost because the library failed to load (a half-synced vendor
  directory, a damaged file). When it cannot be imported every base below is a stand-in that raises
  `SubscriptionsUnavailable` the moment it is INSTANTIATED (or called), so importing `printer_ops` always
  works; the watch wiring catches that error (`UNAVAILABLE` holds its text) and the alert falls through to the
  `tg` fallback, which needs none of this. A library that does load is used as is.

INVARIANTS: stdlib only; importing this module never raises.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cli.agenttools_loader import SubscriptionsUnavailable, load_subscriptions

__all__ = ["UNAVAILABLE", "AgentSpawnerBase", "AgentUnavailable", "DeliveryStateBase", "EntryCodecBase", "OmpLiveBase",
           "RegistryBase", "SpawnRefused", "SubscriptionsUnavailable", "atomic_write", "consecutive_failures", "flock",
           "iso"]

if TYPE_CHECKING:
    from agenttools_subscriptions.fsutil import atomic_write, flock
    from agenttools_subscriptions.omp_live import OmpLive as OmpLiveBase
    from agenttools_subscriptions.registry import EntryCodec as EntryCodecBase
    from agenttools_subscriptions.registry import Registry as RegistryBase
    from agenttools_subscriptions.spawner import AgentSpawner as AgentSpawnerBase
    from agenttools_subscriptions.spawner import AgentUnavailable, SpawnRefused
    from agenttools_subscriptions.state import DeliveryState as DeliveryStateBase
    from agenttools_subscriptions.state import consecutive_failures, iso

    UNAVAILABLE: str | None
else:
    UNAVAILABLE = None
    try:
        import importlib

        load_subscriptions()

        def _member(module: str, name: str) -> Any:
            return getattr(importlib.import_module(f"agenttools_subscriptions.{module}"), name)

        atomic_write, flock = _member("fsutil", "atomic_write"), _member("fsutil", "flock")
        OmpLiveBase = _member("omp_live", "OmpLive")
        EntryCodecBase, RegistryBase = _member("registry", "EntryCodec"), _member("registry", "Registry")
        AgentSpawnerBase = _member("spawner", "AgentSpawner")
        AgentUnavailable, SpawnRefused = _member("spawner", "AgentUnavailable"), _member("spawner", "SpawnRefused")
        DeliveryStateBase = _member("state", "DeliveryState")
        consecutive_failures, iso = _member("state", "consecutive_failures"), _member("state", "iso")
    except Exception as exc:  # SubscriptionsUnavailable, or a library whose names are not what this module needs
        UNAVAILABLE = str(exc) if isinstance(exc, SubscriptionsUnavailable) else f"{exc.__class__.__name__}: {exc}"

        def _why() -> SubscriptionsUnavailable:
            return SubscriptionsUnavailable(f"the agent-tools subscription library is unavailable: {UNAVAILABLE}")

        def _unavailable_class(name: str) -> type:
            def __init__(self: object, *args: Any, **kwargs: Any) -> None:
                raise _why()

            def __class_getitem__(cls: type, item: object) -> type:   # `RegistryBase[Subscription]` keeps working
                return cls

            return type(name, (), {"__init__": __init__, "__class_getitem__": classmethod(__class_getitem__)})

        def _unavailable_function(*args: Any, **kwargs: Any) -> Any:
            raise _why()

        class SpawnRefused(RuntimeError):  # type: ignore[no-redef]
            """Stand-in: nothing can be spawned without the library."""

        class AgentUnavailable(RuntimeError):  # type: ignore[no-redef]
            """Stand-in with the real one's `counter` attribute."""

            def __init__(self, message: str, counter: str) -> None:
                super().__init__(message)
                self.counter = counter

        OmpLiveBase, EntryCodecBase, RegistryBase = (_unavailable_class(n) for n in ("OmpLive", "EntryCodec", "Registry"))
        AgentSpawnerBase, DeliveryStateBase = _unavailable_class("AgentSpawner"), _unavailable_class("DeliveryState")
        atomic_write = flock = consecutive_failures = iso = _unavailable_function
