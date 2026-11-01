"""agenttools_subscriptions — topics, subscribers and an auto-started agent for any event source.

Generalised from 3d-cli's printer alert delivery (a subscribed live omp session first, a temporary
omp agent when nobody is subscribed, the human only when nobody can judge). stdlib only.

    from agenttools_subscriptions import Event, build_router
    router = build_router()
    router.publish(Event(topic="errors", kind="crash", severity="warning", source="gnome-shell",
                         text="gnome-shell crashed (SIGSEGV)", key="gnome-shell|SIGSEGV|mtk_anonymous_file_open_fd"))

See ``README.md`` and ``docs/specs/2026-11-01-event-subscriptions.md``.
"""

from __future__ import annotations

from .eventqueue import ACKED, DELIVERED, ESCALATED, HELD, PENDING, EventQueue
from .fsutil import atomic_write, flock
from .model import CRITICAL, INFO, SEVERITIES, WARNING, Event, Subscription, severity_rank
from .omp_live import OmpLive
from .registry import EntryCodec, Registry, RegistryError, SubscriptionCodec, make_subscription
from .router import Outcome, Router, build_router
from .spawner import AgentSpawner, AgentUnavailable, SpawnRefused
from .state import DeliveryState
from .topics import TopicConfig, Topics

__all__ = [
    "ACKED", "CRITICAL", "DELIVERED", "ESCALATED", "HELD", "INFO", "PENDING", "SEVERITIES", "WARNING",
    "AgentSpawner", "AgentUnavailable", "DeliveryState", "EntryCodec", "Event", "EventQueue", "OmpLive",
    "Outcome", "Registry", "RegistryError", "Router", "SpawnRefused", "Subscription", "SubscriptionCodec",
    "TopicConfig", "Topics", "atomic_write", "build_router", "flock", "make_subscription", "severity_rank",
]
