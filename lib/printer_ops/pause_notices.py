"""Keep native pause facts intact until the configured phone transport succeeds."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
from _thread import LockType
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from printer_ops.pause_delivery import ACTIONABLE_OUTCOMES, notification_route
from printer_ops.watch import Event, severity_rank


def notice_key(event: Event) -> str | None:
    data = event.data if event.kind == "auto_pause" else event.data.get("auto_pause")
    if not isinstance(data, dict) or data.get("outcome") not in ACTIONABLE_OUTCOMES:
        return None
    if notification_route(event) is not None:
        return None
    identity = [event.printer, event.ts, *[data.get(k) for k in
                ("job_id", "filename", "trigger_key", "outcome", "detail")]]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def notice_groups(events: list[Event]) -> tuple[list[Event], list[list[Event]]]:
    ordinary: list[Event] = []
    grouped: dict[str, list[Event]] = {}
    for event in events:
        key = notice_key(event)
        if key is None:
            ordinary.append(event)
        else:
            grouped.setdefault(key, []).append(event)
    return ordinary, list(grouped.values())


@dataclass(frozen=True)
class Notice:
    key: str
    printer: str
    text: str
    frames: list[str]
    severity: int
    event_ts: float
    job: str

    @classmethod
    def make(cls, events: list[Event], text: str, frames: list[str]) -> Notice:
        event = next(event for event in events if notice_key(event) is not None)
        data = event.data if event.kind == "auto_pause" else event.data["auto_pause"]
        return cls(str(notice_key(event)), event.printer, text, frames,
                   max(severity_rank(item.severity) for item in events), event.ts,
                   str(data.get("filename") or data.get("job_id") or "unidentified at the time"))

    def message(self, delayed: bool) -> str:
        if not delayed:
            return self.text
        stamp = datetime.fromtimestamp(self.event_ts, timezone.utc).isoformat(timespec="seconds")
        return f"Delayed notice about {self.printer}: event {stamp}, job {self.job}.\n{self.text}"


def _notice_row(data: object, key: str) -> dict[str, Any] | None:
    if not isinstance(data, dict) or data.get("key") != key:
        return None
    fields = ("printer", "text", "job")
    if not all(isinstance(data.get(name), str) for name in fields):
        return None
    frames = data.get("frames")
    if not isinstance(frames, list) or not all(isinstance(frame, str) for frame in frames):
        return None
    if not isinstance(data.get("severity"), int) or not isinstance(data.get("event_ts"), (int, float)):
        return None
    if not isinstance(data.get("sent"), bool):
        return None
    return data


class NoticeOutbox:
    """One private record per native action; a success is authoritative even if disk bookkeeping fails.

    Per-record locks serialize different watcher processes. A failed disk write keeps the same
    pending notice in memory and is reported; persistence across restart then cannot be promised.
    Only a successful transport marks a record sent. No printer command is issued here.
    """

    def __init__(self, directory: Path | None, log: Callable[[str], None]) -> None:
        self.directory = directory
        self.log = log
        self.rows: dict[str, dict[str, Any]] = {}
        self.lock = threading.RLock()
        self._key_locks: dict[str, LockType] = {}

    def _warn(self, message: str) -> None:
        with contextlib.suppress(Exception):
            self.log(message)

    def _read(self, key: str) -> dict[str, Any] | None:
        local = self.rows.get(key)
        if local is not None and local.get("sent") is True:
            return local
        if self.directory is None:
            return local
        try:
            data = json.loads((self.directory / f"{key}.json").read_text())
        except FileNotFoundError:
            return local
        except (OSError, ValueError) as exc:
            self._warn(f"cannot read pending pause notice {key}: {exc}")
            return local
        return _notice_row(data, key) or local

    def _save(self, row: dict[str, Any]) -> None:
        self.rows[row["key"]] = row
        if self.directory is None:
            return
        from printer_ops.subscriptions import atomic_write

        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write(self.directory / f"{row['key']}.json", json.dumps(row, ensure_ascii=False))
        except OSError as exc:
            self._warn(f"cannot persist pause notice {row['key']}: {exc}; retained in memory")

    def _key_lock(self, key: str) -> LockType:
        with self.lock:
            return self._key_locks.setdefault(key, threading.Lock())

    @contextlib.contextmanager
    def _file_lock(self, key: str) -> Iterator[bool]:
        import fcntl

        if self.directory is None:
            yield True
            return
        descriptor = None
        try:
            try:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                descriptor = os.open(self.directory / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            except OSError as exc:
                self._warn(f"cannot lock pause notice {key}: {exc}; using process-local delivery")
            yield True
        finally:
            if descriptor is not None:
                with contextlib.suppress(OSError):
                    os.close(descriptor)  # closing the descriptor releases its flock

    @contextlib.contextmanager
    def _locked(self, key: str) -> Iterator[bool]:
        claim = self._key_lock(key)
        if not claim.acquire(blocking=False):
            yield False
            return
        try:
            with self._file_lock(key) as acquired:
                yield acquired
        finally:
            claim.release()

    def _known_success(self, key: str) -> bool:
        with self.lock:
            row = self._read(key)
            return row is not None and row.get("sent") is True

    def _remember_pending(self, notice: Notice) -> None:
        # A busy other process may already have written success: never replace its disk row.
        with self.lock:
            self.rows.setdefault(notice.key, {**asdict(notice), "sent": False})

    def _prepare(self, notice: Notice, retry: bool) -> dict[str, Any] | bool | None:
        with self.lock:
            row = self._read(notice.key)
            if row is not None and row.get("sent") is True:
                return False
            if row is not None and not retry:
                return None
            row = row or {**asdict(notice), "sent": False}
            self._save(row)
            return row

    def send(self, notice: Notice, send: Callable[[str, list[str]], None], *,
             retry: bool = False, delayed: bool = False) -> bool | None:
        """True = new successful send, False = earlier actual success, None = queued/in flight."""
        if self._known_success(notice.key):
            return False
        with self._locked(notice.key) as acquired:
            if not acquired:
                self._remember_pending(notice)
                return None
            row = self._prepare(notice, retry)
            if not isinstance(row, dict):
                return row
            retained = self._as_notice(row)
            send(retained.message(delayed), retained.frames)
            with self.lock:
                self._save({**row, "sent": True})
            return True

    @staticmethod
    def _as_notice(row: dict[str, Any]) -> Notice:
        return Notice(**{name: row[name] for name in Notice.__dataclass_fields__})

    def pending(self, printers: set[str]) -> list[Notice]:
        with self.lock:
            keys = set(self.rows)
            if self.directory is not None:
                keys.update(path.stem for path in self.directory.glob("*.json"))
            rows = [self._read(key) for key in keys]
            return [self._as_notice(row) for row in rows if row is not None
                    and row.get("sent") is False and row["printer"] in printers]
