"""Event and subscription value types and the severity ladder."""

from __future__ import annotations

import fnmatch
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Tuple

INFO, WARNING, CRITICAL = "info", "warning", "critical"
SEVERITIES = (INFO, WARNING, CRITICAL)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def severity_rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else 0


def valid_name(value: str) -> bool:
    return bool(_NAME.fullmatch(value or ""))


def glob_match(globs: Tuple[str, ...], value: str) -> bool:
    """True when ``globs`` is empty (no filter) or any fnmatch glob matches ``value``."""
    return not globs or any(fnmatch.fnmatchcase(value, g) for g in globs)


@dataclass(frozen=True)
class Event:
    """One thing that happened. ``key`` is the producer's normalised signature (never pid/time)."""

    topic: str
    kind: str
    severity: str
    source: str
    text: str
    data: Dict[str, Any] = field(default_factory=dict)
    ts: float = 0.0
    key: str = ""
    frames: Tuple[str, ...] = ()

    @property
    def fingerprint(self) -> str:
        """Stable id of "the same problem again": topic + key (or kind + source + first text line)."""
        basis = self.key or f"{self.kind}|{self.source}|{(self.text or '').strip().splitlines()[:1]}"
        return hashlib.sha256(f"{self.topic}|{basis}".encode()).hexdigest()[:16]

    def to_json(self) -> Dict[str, Any]:
        return {
            "topic": self.topic, "kind": self.kind, "severity": self.severity, "source": self.source,
            "text": self.text, "data": self.data, "ts": self.ts, "key": self.key, "frames": list(self.frames),
        }

    @staticmethod
    def from_json(raw: Dict[str, Any]) -> "Event":
        return Event(
            topic=str(raw.get("topic", "")), kind=str(raw.get("kind", "")),
            severity=str(raw.get("severity", INFO)), source=str(raw.get("source", "")),
            text=str(raw.get("text", "")), data=dict(raw.get("data") or {}), ts=float(raw.get("ts") or 0.0),
            key=str(raw.get("key", "")), frames=tuple(str(f) for f in raw.get("frames") or ()),
        )


def subscription_id(topic: str, target: str, kinds: Tuple[str, ...], sources: Tuple[str, ...]) -> str:
    key = "|".join([topic, target, ",".join(kinds), ",".join(sources)])
    return "s" + hashlib.sha1(key.encode()).hexdigest()[:10]


@dataclass(frozen=True)
class Subscription:
    """A subscriber of one topic: an omp session (``session``) or a tmux pane (``tmux``)."""

    id: str
    topic: str
    session: str = ""
    tmux: str = ""
    kinds: Tuple[str, ...] = ()
    sources: Tuple[str, ...] = ()
    min_severity: str = INFO
    note: str = ""
    created: str = ""
    once: bool = False
    auto: bool = False

    @property
    def target(self) -> str:
        return f"session {self.session}" if self.session else f"tmux {self.tmux}"

    def matches(self, event: Event) -> bool:
        return (
            event.topic == self.topic
            and glob_match(self.kinds, event.kind)
            and glob_match(self.sources, event.source)
            and severity_rank(event.severity) >= severity_rank(self.min_severity)
        )

    def covers_topic(self) -> bool:
        """Takes everything the topic's auto agent would get (so the agent may hand over)."""
        return not self.kinds and not self.sources and severity_rank(self.min_severity) <= severity_rank(WARNING)

    def filters(self) -> str:
        return (
            f"topic {self.topic}; kinds {','.join(self.kinds) or 'all'}; "
            f"sources {','.join(self.sources) or 'all'}; min {self.min_severity}"
        )

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "id": self.id, "topic": self.topic, "kinds": list(self.kinds), "sources": list(self.sources),
            "min_severity": self.min_severity, "note": self.note, "created": self.created,
        }
        out["session" if self.session else "tmux"] = self.session or self.tmux
        if self.once:
            out["once"] = True
        if self.auto:
            out["auto"] = True
        return out
