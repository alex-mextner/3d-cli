"""The durable event queue: one JSON file per event, ``<root>/<topic>/<id>.json``.

An event is written (fsync + atomic rename) BEFORE any delivery is tried, so nothing a producer
published is ever lost to a crash or a missing subscriber. States::

    pending -> delivered -> acked          (the normal path)
    pending/delivered -> escalated         (retries used up: the human was told)
    held                                   (kill switch was on when it arrived)
    dropped                                (acked and pruned from a full queue; logged by the caller)
"""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .fsutil import atomic_write, flock, lock_path
from .model import Event

PENDING, DELIVERED, ACKED, HELD, ESCALATED, DROPPED = "pending", "delivered", "acked", "held", "escalated", "dropped"
OPEN_STATES = (PENDING, DELIVERED, ESCALATED)
Record = Dict[str, Any]


def _new_id(now: float, fingerprint: str) -> str:
    return f"ev-{int(now * 1000):013d}-{fingerprint[:6]}-{uuid.uuid4().hex[:4]}"


def is_duplicate(rec: Record, now: float, window_s: float) -> bool:
    """Is a new event with this record's fingerprint "the same problem again"? An open event repeats
    while it was seen within the window; an acked one only until the window after its ack ends (then a
    recurrence is a new event: the fix did not hold)."""
    if rec.get("state") == ACKED:
        acked = rec.get("acked_ts")
        return isinstance(acked, (int, float)) and 0 <= now - acked < window_s
    if rec.get("state") in (HELD, DROPPED):
        return False
    return 0 <= now - float(rec.get("last_seen", 0)) < window_s


class EventQueue:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _dir(self, topic: str) -> Path:
        return self.root / topic

    def _file(self, topic: str, event_id: str) -> Path:
        return self._dir(topic) / f"{event_id}.json"

    def _lock(self, topic: str) -> Path:
        return lock_path(self._dir(topic) / ".queue")

    @staticmethod
    def _read(path: Path) -> Optional[Record]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def get(self, event_id: str) -> Optional[Record]:
        """A record by id or unique id prefix, across topics."""
        found = [r for r in self.list() if str(r["id"]) == event_id] or \
                [r for r in self.list() if str(r["id"]).startswith(event_id)]
        return found[0] if len(found) == 1 else None

    def _topics(self, topic: Optional[str]) -> List[str]:
        if topic:
            return [topic]
        return sorted(p.name for p in self.root.iterdir() if p.is_dir()) if self.root.is_dir() else []

    def list(self, topic: Optional[str] = None, states: Optional[Sequence[str]] = None) -> List[Record]:
        out: List[Record] = []
        for t in self._topics(topic):
            for p in sorted(self._dir(t).glob("ev-*.json")):
                rec = self._read(p)
                if rec and (states is None or rec.get("state") in states):
                    out.append(rec)
        return out

    def _write(self, rec: Record) -> None:
        atomic_write(self._file(rec["topic"], rec["id"]), json.dumps(rec, ensure_ascii=False, indent=1))

    def add_or_bump(self, event: Event, now: float, window_s: float, *, state: str = PENDING) -> Tuple[Record, bool]:
        """Persist ``event``; a duplicate (same fingerprint inside the window) only bumps ``count`` and
        ``last_seen`` of the existing record. -> (record, is_new)."""
        fp = event.fingerprint
        with flock(self._lock(event.topic)):
            for rec in reversed(self.list(event.topic)):
                if rec.get("fingerprint") == fp and is_duplicate(rec, now, window_s):
                    rec["count"] = int(rec.get("count", 1)) + 1
                    rec["last_seen"] = now
                    self._write(rec)
                    return rec, False
            rec = {"id": _new_id(now, fp), "topic": event.topic, "fingerprint": fp, "event": event.to_json(),
                   "state": state, "count": 1, "first_seen": now, "last_seen": now, "attempts": []}
            self._write(rec)
            return rec, True

    def update(self, topic: str, event_id: str, change: Callable[[Record], Any]) -> Any:
        with flock(self._lock(topic)):
            rec = self._read(self._file(topic, event_id))
            if rec is None:
                return None
            result = change(rec)
            self._write(rec)
            return result

    def prune(self, topic: str, max_events: int) -> List[str]:
        """Beyond ``max_events`` records the oldest ACKED/DROPPED ones are deleted (open events never
        are). Returns the deleted ids so the caller can log them: nothing leaves the queue silently."""
        gone: List[str] = []
        with flock(self._lock(topic)):
            recs = self.list(topic)
            excess = len(recs) - max_events
            for rec in recs:
                if excess <= 0:
                    break
                if rec.get("state") in (ACKED, DROPPED):
                    with contextlib.suppress(OSError):
                        os.unlink(self._file(topic, rec["id"]))
                    gone.append(rec["id"])
                    excess -= 1
        return gone

