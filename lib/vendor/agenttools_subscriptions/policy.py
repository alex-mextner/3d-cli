"""Pure rate/limit decisions (every function takes the clock, none touches disk)."""

from __future__ import annotations

from typing import Any, Dict, List

HOUR_S = 3600.0
GLOBAL_SPAWNS_PER_HOUR = 6


def delivery_budget(row: Dict[str, Any], now: float, limit: int, window_s: float) -> bool:
    """Token bucket as a sliding window: may another message go to this subscriber now? When it may, the
    send is recorded in ``row['sent']`` (a list of timestamps); ``limit`` 0 means no limit."""
    if limit <= 0:
        return True
    sent: List[float] = [t for t in row.get("sent", []) if isinstance(t, (int, float)) and 0 <= now - t < window_s]
    if len(sent) >= limit:
        row["sent"] = sent
        return False
    row["sent"] = [*sent, now]
    return True


def spawns_last_hour(history: List[Any], now: float) -> int:
    return sum(1 for t in history if isinstance(t, (int, float)) and 0 <= now - t < HOUR_S)


def record_spawn(history: List[Any], now: float) -> List[float]:
    """The spawn history with ``now`` added and entries older than an hour dropped."""
    kept = [t for t in history if isinstance(t, (int, float)) and 0 <= now - t < HOUR_S]
    return [*kept, now]
