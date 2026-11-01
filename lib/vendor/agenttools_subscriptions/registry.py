"""The subscriber registry: a locked, atomically replaced file of entries.

Generalised from 3d-cli's ``printer_ops.subscriptions.Registry``. Reads are lock-free (writes are
atomic renames); every change is a read-modify-write under ``<file>.lock``. The leaf format is a
codec so a consumer keeps its own entry type and file format (3d-cli keeps its printer entries in
YAML, byte for byte); the default codec stores :class:`~.model.Subscription` as JSON.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any, Callable, Dict, Generic, List, Optional, Tuple, Type, TypeVar

from .fsutil import atomic_write, flock, lock_path
from .model import INFO, SEVERITIES, Subscription, subscription_id, valid_name

T = TypeVar("T")
DEFAULT_PRUNE_DAYS = 3.0   # a session dead for longer is removed from the registry (0 = never)


class RegistryError(Exception):
    """The registry file is unreadable or invalid."""


class EntryCodec(Generic[T]):
    """How one registry entry is read, written and identified. Subclass for another entry type."""

    file_format = "json"   # "json" or "yaml" (PyYAML is imported lazily, only for yaml)
    header = ""            # comment text written before the body (yaml only)
    list_key = "subscriptions"
    error_type: Type[Exception] = RegistryError
    parse_errors: Tuple[Type[BaseException], ...] = (ValueError,)

    def parse(self, raw: Dict[str, Any], where: str) -> T:
        raise NotImplementedError

    def dump(self, entry: T) -> Dict[str, Any]:
        raise NotImplementedError

    def ident(self, entry: T) -> str:
        raise NotImplementedError

    def same(self, a: T, b: T) -> bool:
        """The two entries are the same subscription (an update, not a new entry)."""
        raise NotImplementedError

    def merge(self, old: T, new: T) -> T:
        """``new`` replacing ``old``: keeps what must survive an update (id, created)."""
        raise NotImplementedError

    def fail(self, path: Path, why: str) -> Exception:
        return self.error_type(f"{path}: {why}")

    def raw_ok(self, raw: Any) -> Optional[str]:
        """Why a raw entry is not even a mapping this codec can parse (None = fine)."""
        return None if isinstance(raw, dict) else "must be a mapping"

    def message_of(self, exc: BaseException) -> str:
        return str(getattr(exc, "message", None) or exc)


class Registry(Generic[T]):
    """``{subscriptions: [entry, ...], <settings>...}`` in one file."""

    def __init__(self, path: Path, codec: EntryCodec[T]) -> None:
        self.path = path
        self.codec = codec

    def _error(self, why: str) -> Exception:
        return self.codec.fail(self.path, why)

    def _read_doc(self) -> Any:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise self._error(f"cannot read: {exc}") from exc
        if self.codec.file_format == "yaml":
            import yaml
            try:
                return yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise self._error(f"invalid YAML: {exc}") from exc
        try:
            return json.loads(text) if text.strip() else None
        except ValueError as exc:
            raise self._error(f"invalid JSON: {exc}") from exc

    def load(self) -> List[T]:
        data = self._read_doc()
        key = self.codec.list_key
        if data is None:
            return []
        if not isinstance(data, dict) or not isinstance(data.get(key, []), list):
            raise self._error(f"top level must be `{key}: [ ... ]`")
        days = data.get("prune_after_days")
        if days is not None and (isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0):
            raise self._error("prune_after_days must be a number of days >= 0 (0 = never prune)")
        out = [self._entry(i, raw) for i, raw in enumerate(data.get(key) or [])]
        ids = [self.codec.ident(e) for e in out]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise self._error(f"duplicate id(s) {', '.join(dup)}")
        return out

    def _entry(self, index: int, raw: Any) -> T:
        where = f"{self.codec.list_key}[{index}]."
        bad = self.codec.raw_ok(raw)
        if bad:
            raise self._error(f"{where[:-1]} {bad}")
        try:
            return self.codec.parse(raw, where)
        except self.codec.parse_errors as exc:
            raise self._error(self.codec.message_of(exc)) from exc

    def settings(self) -> Dict[str, Any]:
        """The top-level keys other than the entry list (``prune_after_days``); {} when unreadable."""
        try:
            data = self._read_doc()
        except Exception:  # the settings of a broken file are simply unknown
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if k != self.codec.list_key}

    def prune_after_days(self) -> float:
        """Days a dead session may stay registered; a bad value (``load`` reports it) means the default."""
        days = self.settings().get("prune_after_days", DEFAULT_PRUNE_DAYS)
        if isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0:
            return DEFAULT_PRUNE_DAYS
        return float(days)

    def save(self, entries: List[T]) -> None:
        doc = {**self.settings(), self.codec.list_key: [self.codec.dump(e) for e in entries]}
        if self.codec.file_format == "yaml":
            import yaml
            body = self.codec.header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
        else:
            body = json.dumps(doc, ensure_ascii=False, indent=1) + "\n"
        atomic_write(self.path, body)

    def update(self, change: Callable[[List[T]], List[T]]) -> List[T]:
        with flock(lock_path(self.path)):
            new = change(self.load())
            self.save(new)
            return new

    def put(self, entry: T) -> Tuple[T, bool]:
        """Add, or update the entry the codec says is the same subscription. -> (entry, is_new)."""
        got: Dict[str, Any] = {}

        def change(entries: List[T]) -> List[T]:
            old = next((e for e in entries if self.codec.same(e, entry)), None)
            if old is None and any(self.codec.ident(e) == self.codec.ident(entry) for e in entries):
                raise self._error(f"id {self.codec.ident(entry)} of the new entry collides with another subscription")
            new = self.codec.merge(old, entry) if old is not None else entry
            got.update(entry=new, new=old is None)
            if old is None:
                return [*entries, new]
            return [new if self.codec.same(e, entry) else e for e in entries]

        self.update(change)
        return got["entry"], got["new"]

    def remove(self, pick: Callable[[T], bool]) -> List[T]:
        gone: List[T] = []

        def change(entries: List[T]) -> List[T]:
            gone.extend(e for e in entries if pick(e))
            return [e for e in entries if not pick(e)]

        self.update(change)
        return gone


class SubscriptionCodec(EntryCodec[Subscription]):
    """The default entry: a :class:`Subscription` as a JSON object."""

    def parse(self, raw: Dict[str, Any], where: str) -> Subscription:
        topic = str(raw.get("topic") or "")
        session, tmux = str(raw.get("session") or ""), str(raw.get("tmux") or "")
        if not valid_name(topic):
            raise ValueError(f"{where}topic: {topic!r} is not a valid topic name")
        if bool(session) == bool(tmux):
            raise ValueError(f"{where} needs exactly one of `session` and `tmux`")
        severity = str(raw.get("min_severity") or INFO)
        if severity not in SEVERITIES:
            raise ValueError(f"{where}min_severity: {severity!r} is not one of {', '.join(SEVERITIES)}")
        kinds = tuple(sorted({str(k) for k in raw.get("kinds") or ()}))
        sources = tuple(sorted({str(s) for s in raw.get("sources") or ()}))
        sid = str(raw.get("id") or subscription_id(topic, session or tmux, kinds, sources))
        return Subscription(id=sid, topic=topic, session=session, tmux=tmux, kinds=kinds, sources=sources,
                            min_severity=severity, note=str(raw.get("note") or ""),
                            created=str(raw.get("created") or ""), once=bool(raw.get("once", False)),
                            auto=bool(raw.get("auto", False)))

    def dump(self, entry: Subscription) -> Dict[str, Any]:
        return entry.to_dict()

    def ident(self, entry: Subscription) -> str:
        return entry.id

    def same(self, a: Subscription, b: Subscription) -> bool:
        return (a.topic, a.session, a.tmux, a.kinds, a.sources) == (b.topic, b.session, b.tmux, b.kinds, b.sources)

    def merge(self, old: Subscription, new: Subscription) -> Subscription:
        return dataclasses.replace(new, id=old.id, created=old.created or new.created)


def make_subscription(*, topic: str, session: str = "", tmux: str = "", kinds: Tuple[str, ...] = (),
                      sources: Tuple[str, ...] = (), min_severity: str = INFO, note: str = "",
                      created: str = "", once: bool = False, auto: bool = False) -> Subscription:
    """A validated subscription (same rules as the registry reader)."""
    raw = {"topic": topic, "session": session, "tmux": tmux, "kinds": list(kinds), "sources": list(sources),
           "min_severity": min_severity, "note": note, "created": created, "once": once, "auto": auto}
    return SubscriptionCodec().parse(raw, "")


def default_registry(path: Optional[Path] = None) -> "Registry[Subscription]":
    from . import paths
    return Registry(path or paths.registry_path(), SubscriptionCodec())
