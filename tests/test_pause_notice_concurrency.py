"""Mocked notice claims never wait behind another network delivery."""
from __future__ import annotations

import contextlib
import errno
import json
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from printer_ops.pause_notices import Notice, NoticeOutbox


def notice(key: str = "a") -> Notice:
    return Notice(key * 64, "fixture-printer", "fixture native pause fact", [], 2, 100.0, "fixture.gcode")


class BookkeepingLock:
    def __init__(self) -> None:
        self.depth = 0

    def __enter__(self) -> BookkeepingLock:
        self.depth += 1
        return self

    def __exit__(self, *_args: Any) -> None:
        self.depth -= 1


def test_notice_transport_does_not_hold_the_shared_bookkeeping_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    box = NoticeOutbox(None, lambda _message: None)
    lock = BookkeepingLock()
    monkeypatch.setattr(box, "lock", lock)
    sent = []

    def transport(text: str, _frames: list[str]) -> None:
        assert lock.depth == 0, "a slow notice must not hold the lock for every other notice"
        sent.append(text)

    assert box.send(notice(), transport) is True
    assert sent == [notice().text]


def test_busy_local_notice_is_retained_without_blocking_a_different_key() -> None:
    box = NoticeOutbox(None, lambda _message: None)
    first, second = notice("a"), notice("b")
    sent = []

    def transport(text: str, _frames: list[str]) -> None:
        sent.append(text)

    with box._locked(first.key):
        assert box.send(first, transport) is None
        assert box.pending({first.printer}) == [first]
        assert box.send(second, transport) is True
    assert box.send(first, transport, retry=True, delayed=True) is True
    assert len(sent) == 2 and sent[-1].startswith("Delayed notice about fixture-printer:")


def test_busy_file_claim_never_falls_back_or_overwrites_another_process_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import fcntl

    box = NoticeOutbox(tmp_path / "outbox", lambda _message: None)
    item = notice()
    assert box.directory is not None
    disk = box.directory / f"{item.key}.json"
    flags_seen = []
    successful = json.dumps({**asdict(item), "sent": True})

    def busy(_fd: int, flags: int) -> None:
        flags_seen.append(flags)
        disk.write_text(successful)
        raise BlockingIOError(errno.EWOULDBLOCK, "fixture claim is busy")

    monkeypatch.setattr(fcntl, "flock", busy)
    sent = []
    assert box.send(item, lambda *_args: sent.append(True)) is None
    assert not sent
    assert flags_seen == [fcntl.LOCK_EX | fcntl.LOCK_NB]
    assert box.rows[item.key]["sent"] is False, "the busy request stays only in memory"
    assert disk.read_text() == successful
    assert box.pending({item.printer}) == []


@pytest.mark.parametrize("durable", [False, True])
def test_known_success_remains_authoritative_before_any_busy_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, durable: bool,
) -> None:
    box = NoticeOutbox(tmp_path / "outbox" if durable else None, lambda _message: None)
    item = notice()
    assert box.send(item, lambda *_args: None) is True
    if durable:
        box.rows.clear()

    @contextlib.contextmanager
    def forbidden_claim(_key: str) -> Iterator[bool]:
        pytest.fail("an already delivered notice must not wait for or reacquire a claim")
        yield False

    monkeypatch.setattr(box, "_locked", forbidden_claim)
    assert box.send(item, lambda *_args: pytest.fail("actual success must not be sent again")) is False
