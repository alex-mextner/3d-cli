"""agentsub.py — the vendored agent-tools subscription library as the printer alert chain uses it.

WHAT: the base classes and helpers `printer_ops` builds on: `OmpLiveBase` (omp-live status/send with receipt),
  `RegistryBase` + `EntryCodecBase` (the locked subscriber file), `DeliveryStateBase` (locked delivery state),
  `AgentSpawnerBase` (omp in tmux with restart limit), `flock`, `atomic_write`, `iso`, `consecutive_failures`.
  The mechanics live in agent-tools (`lib/vendor/agenttools_subscriptions`, see
  `scripts/sync_agenttools_subscriptions.py`); what stays in `printer_ops` is everything about printers: the
  entry fields, matching, message texts, the tg limiter, the temporary agent's role.

WHY THE STAND-INS: an alert must never be lost because the library failed to load (a half-synced vendor
  directory, a damaged file). When it cannot be imported `UNAVAILABLE` holds the reason and every base below is a
  stand-in, so importing `printer_ops` always works:
    - the registry, omp-live and spawner bases raise `SubscriptionsUnavailable` when INSTANTIATED (the watch wiring
      then builds `UnavailableSubscriptionSink` and an agent sink without agents, `3d printer subscribe` reports
      the error);
    - `DeliveryStateBase` works without a file: reads are empty, claims are granted, recordings are dropped and
      `update` reports an unusable state, which is exactly what makes the tg limiter send every alert instead of
      muting one (and lets the held-service and supervisor notices go out unthrottled).
  A library that does load is used as is.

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

        class DeliveryStateBase:  # type: ignore[no-redef]
            """No state file (see the module docstring)."""

            scope_key = "last_scope"

            def __init__(self, path: Any = None, *, log: Any = None) -> None:
                self.path = path

            def read(self) -> dict[str, Any]:
                return {"subscriptions": {}, "agents": {}, "counters": {}, "limiter": {}, "pruned": []}

            def update(self, change: Any) -> None:
                return None

            def claim_warning(self, key: str, now: float, every_s: float, *, fail_open: bool = False) -> bool:
                return True

            def release_warning(self, key: str) -> None:
                return None

            def bump(self, scope: str, name: str, n: int = 1) -> None:
                return None

            def record_delivery(self, *args: Any, **kwargs: Any) -> None:
                return None

            def record_pruned(self, *args: Any, **kwargs: Any) -> None:
                return None

            mark_dead = mark_live = set_agent = record_pruned

            def agent(self, scope: str) -> dict[str, Any]:
                return {}

            def claim_start(self, scope: str, now: float, every_s: float) -> bool:
                return False

        OmpLiveBase, EntryCodecBase, RegistryBase = (_unavailable_class(n) for n in ("OmpLive", "EntryCodec", "Registry"))
        AgentSpawnerBase = _unavailable_class("AgentSpawner")
        atomic_write = flock = consecutive_failures = iso = _unavailable_function
