"""The delivery state shared by every process: who got what, who is dead, who may start an agent.

Lifted from 3d-cli's ``DeliveryState`` (same JSON schema, so 3d-cli's ``printer-subscriptions.json``
stays readable): ``subscriptions`` (id -> last delivery/error/``dead_since``), ``agents`` (scope ->
auto-agent row), ``counters`` (scope -> failure counters), ``warnings`` (claimed slots), ``limiter``
(scope -> a consumer's outgoing-message limiter) and ``pruned``. ``scope`` is the thing an agent
watches: a printer for 3d-cli, a topic for agent-sub.
"""

from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .fsutil import atomic_write, flock, lock_path, read_json_dict

PRUNED_KEPT = 20


def iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _ts(value: Any) -> Optional[float]:
    try:
        return datetime.datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def consecutive_failures(row: Dict[str, Any]) -> int:
    """Failed deliveries since the last success. State written before the counter existed has only
    the lifetime ``failed`` total: when its last event was a failure (no success, or an error newer
    than the last success) that total is the best (upper) bound."""
    n = row.get("consecutive_failed")
    if isinstance(n, int) and not isinstance(n, bool):
        return max(n, 0)
    failed = row.get("failed")
    if not isinstance(failed, int) or isinstance(failed, bool) or failed <= 0:
        return 0
    last_ok, last_bad = _ts(row.get("last_ts")), _ts(row.get("last_error_ts"))
    if last_bad is None or (last_ok is not None and last_ok >= last_bad):
        return 0
    return failed


def _default_log(msg: str) -> None:
    print(f"agent-sub: {msg}", file=sys.stderr, flush=True)


class DeliveryState:
    """Shared by every process (flock + atomic replace); failures are logged, never raised."""

    scope_key = "last_scope"   # the row key naming the scope of the last delivery (3d-cli: last_printer)

    def __init__(self, path: Path, *, log: Callable[[str], None] = _default_log) -> None:
        self.path = path
        self.log = log

    def read(self) -> Dict[str, Any]:
        data = read_json_dict(self.path)
        for key in ("subscriptions", "agents", "counters", "limiter"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        if not isinstance(data.get("pruned"), list):
            data["pruned"] = []
        return data

    def update(self, change: Callable[[Dict[str, Any]], Any]) -> Any:
        try:
            with flock(lock_path(self.path)):
                data = self.read()
                result = change(data)
                atomic_write(self.path, json.dumps(data, ensure_ascii=False, indent=1))
                return result
        except OSError as exc:
            self.log(f"state {self.path}: {exc}")
            return None

    def record_delivery(self, sid: str, *, scope: Optional[str], kinds: List[str], count: int, now: float,
                        ok: bool, detail: str) -> None:
        def change(data: Dict[str, Any]) -> None:
            row = data["subscriptions"].setdefault(sid, {})
            if ok:
                row.update({"last_ts": iso(now), self.scope_key: scope, "last_kinds": sorted(set(kinds)),
                            "last_target": detail, "delivered": _count(row.get("delivered")) + count,
                            "consecutive_failed": 0})
            else:
                row.update(last_error=detail, last_error_ts=iso(now), failed=_count(row.get("failed")) + count,
                           consecutive_failed=consecutive_failures(row) + 1)

        self.update(change)

    def mark_dead(self, sid: str, now: float) -> None:
        """The subscription's session is not live: remember since when (first time only)."""
        if "dead_since_ts" in self.read()["subscriptions"].get(sid, {}):
            return

        def change(data: Dict[str, Any]) -> None:
            row = data["subscriptions"].setdefault(sid, {})
            if not isinstance(row.get("dead_since_ts"), (int, float)):
                row.update(dead_since_ts=now, dead_since=iso(now))

        self.update(change)

    def mark_live(self, sid: str) -> None:
        """The session answers again (``omp -r`` keeps the session id): it is no longer dead."""
        row = self.read()["subscriptions"].get(sid)
        if not isinstance(row, dict) or "dead_since_ts" not in row:
            return

        def change(data: Dict[str, Any]) -> None:
            data["subscriptions"].get(sid, {}).pop("dead_since_ts", None)
            data["subscriptions"].get(sid, {}).pop("dead_since", None)

        self.update(change)

    def record_pruned(self, entry: Dict[str, Any], now: float) -> None:
        """Remember a registry entry removed for being dead too long (newest last, PRUNED_KEPT kept)."""
        sid = str(entry.get("id", ""))

        def change(data: Dict[str, Any]) -> None:
            data["subscriptions"].pop(sid, None)
            data["pruned"] = [*data["pruned"], {**entry, "pruned": iso(now)}][-PRUNED_KEPT:]

        self.update(change)

    def claim_warning(self, key: str, now: float, every_s: float, *, fail_open: bool = False) -> bool:
        """True (and the slot is taken) when no warning ``key`` was sent in the last ``every_s`` s. An
        unusable state file refuses the claim, unless ``fail_open``: then it is granted every time."""
        def change(data: Dict[str, Any]) -> bool:
            warned = data.setdefault("warnings", {})
            last = warned.get(key)
            if isinstance(last, (int, float)) and 0 <= now - last < every_s:
                return False
            warned[key] = now
            return True

        claimed = self.update(change)
        if claimed is None and fail_open:
            return True
        return bool(claimed)

    def release_warning(self, key: str) -> None:
        """Give back a slot taken by ``claim_warning(key)``: the warning could not be sent."""
        def change(data: Dict[str, Any]) -> None:
            data.setdefault("warnings", {}).pop(key, None)

        self.update(change)

    def bump(self, scope: str, name: str, n: int = 1) -> None:
        """Count ``n`` more failures of ``scope``'s delivery chain."""
        def change(data: Dict[str, Any]) -> None:
            row = data["counters"].setdefault(scope, {})
            row[name] = int(row.get(name, 0)) + n

        self.update(change)

    def agent(self, scope: str) -> Dict[str, Any]:
        row = self.read()["agents"].get(scope)
        return row if isinstance(row, dict) else {}

    def set_agent(self, scope: str, **fields: Any) -> None:
        def change(data: Dict[str, Any]) -> None:
            data["agents"].setdefault(scope, {}).update(fields)

        self.update(change)

    def claim_start(self, scope: str, now: float, every_s: float) -> bool:
        """True (and the start slot is taken) when no agent was started for ``scope`` in ``every_s``."""
        def change(data: Dict[str, Any]) -> bool:
            row = data["agents"].setdefault(scope, {})
            last = row.get("start_claimed")
            if isinstance(last, (int, float)) and 0 <= now - last < every_s:
                return False
            row["start_claimed"] = now
            return True

        return bool(self.update(change))
