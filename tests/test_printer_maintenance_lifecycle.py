"""Bounded mocked ownership and shutdown checks for notification maintenance."""
from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest

from printer_ops import watch_run, watch_sinks
from printer_ops.watch_sinks import Dispatcher, Sink, TgSink
from test_pause_notice_concurrency import notice


class FakeThread:
    instances: list[FakeThread] = []

    def __init__(self, *, target: Any, args: tuple[Any, ...] = (), name: str = "", daemon: bool = False) -> None:
        self.target, self.args, self.name, self.daemon = target, args, name, daemon
        self.alive = False
        self.joins: list[float] = []
        self.instances.append(self)

    def start(self) -> None:
        self.alive = True

    def join(self, timeout: float) -> None:
        self.joins.append(timeout)
        self.alive = False

    def is_alive(self) -> bool:
        return self.alive


def fake_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeThread.instances = []
    monkeypatch.setattr(watch_sinks, "threading", SimpleNamespace(
        Thread=FakeThread, Event=threading.Event, RLock=threading.RLock,
    ))


def test_start_owns_one_maintenance_worker_and_close_joins_it(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_threads(monkeypatch)
    dispatcher = Dispatcher()
    first = dispatcher.start_maintenance()
    assert dispatcher.start_maintenance() is first
    dispatcher.start()
    assert [thread.name for thread in FakeThread.instances] == ["watch-maintenance", "watch-dispatch"]
    assert dispatcher.close(timeout=1.0) is True
    assert dispatcher._maintenance_stop.is_set()
    assert all(thread.joins and not thread.is_alive() for thread in FakeThread.instances)


class ForbiddenLock:
    def __enter__(self) -> None:
        pytest.fail("maintenance and shutdown must not acquire the dispatch lock")

    def __exit__(self, *_args: Any) -> None:
        pass


def test_maintenance_loop_waits_after_work_and_stops_without_dispatch_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_threads(monkeypatch)
    dispatcher = Dispatcher()
    calls: list[str | float] = []
    stopped = [False]

    def wait(interval: float) -> bool:
        calls.append(interval)
        stopped[0] = True
        return True

    monkeypatch.setattr(dispatcher, "_maintenance_stop", SimpleNamespace(
        is_set=lambda: stopped[0], wait=wait, set=lambda: stopped.__setitem__(0, True),
    ))
    monkeypatch.setattr(dispatcher, "_lock", ForbiddenLock())
    monkeypatch.setattr(dispatcher, "maintain", lambda: calls.append("maintain"))
    thread = dispatcher.start_maintenance(interval_s=300.0)
    thread.target(*thread.args)
    assert calls == ["maintain", 300.0]
    dispatcher.close(timeout=0)


def test_close_stops_retries_before_join_and_reports_shared_budget_exhaustion(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    dispatcher = Dispatcher()
    stop = threading.Event()
    monkeypatch.setattr(dispatcher, "_maintenance_stop", stop, raising=False)
    monkeypatch.setattr(dispatcher, "_lock", ForbiddenLock())
    clock = [100.0]
    monkeypatch.setattr(watch_sinks.time, "monotonic", lambda: clock[0])
    joined: list[tuple[str, float]] = []

    class Join:
        def __init__(self, name: str, spent: float, alive: bool) -> None:
            self.name, self.spent, self.alive = name, spent, alive

        def join(self, timeout: float) -> None:
            assert stop.is_set()
            joined.append((self.name, timeout))
            clock[0] += min(timeout, self.spent)

        def is_alive(self) -> bool:
            return self.alive

    monkeypatch.setattr(dispatcher, "_thread", Join("dispatch", 7.0, False))
    monkeypatch.setattr(dispatcher, "_startup", Join("startup", 1.0, False))
    monkeypatch.setattr(dispatcher, "_maintenance", Join("maintenance", 2.0, True), raising=False)
    budgets = []
    sink = Sink()
    monkeypatch.setattr(sink, "close", lambda timeout: budgets.append(timeout))
    dispatcher.add("fixture-printer", [sink])
    assert dispatcher.close(timeout=10.0) is False
    assert joined == [("dispatch", 10.0), ("startup", 3.0), ("maintenance", 2.0)]
    assert budgets == [0.0]
    assert "still running" in capsys.readouterr().err


def test_maintenance_stops_between_sinks() -> None:
    dispatcher = Dispatcher()
    calls = []

    class First(Sink):
        name = "first"

        def maintain(self) -> None:
            calls.append("first")
            dispatcher._maintenance_stop.set()

    class Second(Sink):
        name = "second"

        def maintain(self) -> None:
            calls.append("second")

    dispatcher.add("fixture-printer", [First(), Second()])
    dispatcher.maintain()
    assert calls == ["first"]


@pytest.mark.parametrize("already_stopped", [False, True])
def test_tg_maintenance_stops_between_notice_attempts(
    monkeypatch: pytest.MonkeyPatch, already_stopped: bool,
) -> None:
    stop = threading.Event()
    if already_stopped:
        stop.set()
    sink = TgSink(runner=lambda *_args, **_kwargs: pytest.fail("no real transport in this contract"))
    calls = []
    monkeypatch.setattr(sink, "_outbox", lambda: SimpleNamespace(pending=lambda _printers: [notice("a"), notice("b")]))

    def attempt(item: Any) -> None:
        calls.append(item.key)
        stop.set()

    monkeypatch.setattr(sink, "_retry_notice", attempt)
    sink.maintain(stop=stop)
    assert calls == ([] if already_stopped else [notice("a").key])


@pytest.mark.parametrize("closed", [True, False])
def test_watch_starts_without_synchronous_maintenance_and_reports_incomplete_close(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, closed: bool,
) -> None:
    from printer_ops import bed

    calls = []

    class WatchDispatcher:
        routes: dict[str, Any] = {}
        last_event: dict[str, Any] = {}

        def add_settings(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def maintain(self) -> None:
            pytest.fail("watch startup and heartbeat must not run notification maintenance inline")

        def start_startup_test(self, *_args: Any) -> None:
            calls.append("startup-test")

        def start(self) -> None:
            calls.append("start")

        def submit(self, _event: Any) -> None:
            pass

        def close(self) -> bool:
            calls.append("close")
            return closed

        def stats(self) -> dict[str, Any]:
            return {}

    heartbeat = SimpleNamespace(path=tmp_path / "heartbeat", write=lambda *_args: calls.append("heartbeat"))
    device = SimpleNamespace(name="fixture-printer")
    monkeypatch.setattr(watch_run, "parse_args", lambda _argv: ([device.name], {"--duration": "0"}))
    monkeypatch.setattr(watch_run, "_watch_devices", lambda *_args: ([device.name], [device]))
    monkeypatch.setattr(watch_run, "settings_for", lambda *_args: {})
    monkeypatch.setattr(watch_run, "Heartbeat", lambda _path: heartbeat)
    monkeypatch.setattr(watch_sinks, "Dispatcher", WatchDispatcher)
    monkeypatch.setattr(watch_run, "_start_streams", lambda *_args: [])
    monkeypatch.setattr(watch_run, "_bed_children", lambda *_args: [])
    monkeypatch.setattr(watch_run, "_watch_wait", lambda *_args: calls.append("watch"))
    monkeypatch.setattr(watch_run.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(bed, "bed_config", lambda _device: {})
    assert watch_run.run([device.name]) == (0 if closed else 1)
    assert calls == ["startup-test", "start", "watch", "close", "heartbeat"]
