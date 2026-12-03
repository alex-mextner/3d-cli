"""Only bound native evidence can pass the fixed gate or be reused across modes."""
from __future__ import annotations

import importlib
import io
import json
import signal
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


class FakeProvider:
    def __init__(self, client: Any) -> None:
        self.client = client
        self.calls: list[str] = []
        self.inputs: dict[str, str] = {}
        self.status = "success"
        self.exit_code = 0
        self.ambiguous = False
        self.reconcile_empty = False
        self.missing_receipt = False
        self.cancel_signal: Any = None
        self.cancelled = False
        self.after_logs: Any = None

    def run(self) -> dict[str, Any]:
        return {"id": 42, "run_number": 6, "workflow_id": "3d-snapshot.yml",
                "workflow_sha": "f" * 40, "status": self.status, "inputs": self.inputs,
                "trigger_event": "workflow_dispatch", "html_url": "https://git.hyperide.ai/ultrabricks/agent-tools/actions/runs/6"}

    def job(self) -> dict[str, Any]:
        return {"id": 77, "run_id": 42, "attempt": 1, "name": "3d full gate", "status": self.status}

    def request(self, operation: str, *args: str, payload: Any = None) -> Any:
        self.calls.append(operation)
        if operation == "main":
            return {"head_sha": "f" * 40, "catalog_sha": "a" * 40,
                    "trusted_files": dict.fromkeys(self.client.TRUSTED_FILES, "1" * 64)}
        if operation == "dispatch":
            return self.dispatch(payload)
        if operation == "reconcile":
            return {"runs": [] if self.reconcile_empty else [self.run()]}
        if operation == "run":
            if self.cancel_signal is not None and not self.cancelled:
                self.cancel_signal.request(signal.SIGINT, None)
                self.cancel_signal.request(signal.SIGTERM, None)
            return self.run()
        if operation == "jobs":
            return [self.job()]
        if operation == "cancel":
            self.cancelled = True
            self.status = "cancelled"
            return {"cancel_requested": True, "run_id": 42, "request_id": self.inputs["request_id"]}
        pytest.fail(f"unexpected native operation {operation}")

    def dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.inputs = dict(payload["inputs"])
        if self.ambiguous:
            raise self.client.ProviderError("dispatch response lost")
        return {"id": 42, "run_number": 6, "workflow_sha": "f" * 40, "inputs": self.inputs}

    def logs(self, run_id: int, job_id: int, attempt: int, request_id: str) -> str:
        self.calls.append("logs")
        assert (run_id, job_id, attempt, request_id) == (42, 77, 1, self.inputs["request_id"])
        if self.after_logs:
            self.after_logs()
        if self.missing_receipt:
            return "2026-11-18T02:00:00Z 3D-TEST \"PASS\"\n"
        value = {"protocol": "3d-snapshot-v1", "inputs": self.inputs, "pytest_args": [],
                 "workflow_sha": "f" * 40, "run_id": 42, "actual_tree": self.inputs["expected_tree"],
                 "gate_id": "3d-full-v1", "gate_argv": self.client.GATE_ARGV,
                 "exit_code": self.exit_code, "status": "success" if self.exit_code == 0 else "failure",
                 "python_version": "3.11"}
        return "2026-11-18T02:00:00.123Z 3D-SNAPSHOT-RESULT " + json.dumps(value) + "\n"


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, FakeProvider, list[str], Any]:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    client = importlib.import_module("test_ci")
    snapshots = importlib.import_module("test_snapshot")
    fake = FakeProvider(client)
    effects: list[str] = []
    monkeypatch.setattr(client, "ROOT", tmp_path / "repo")
    monkeypatch.setattr(client, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(client, "SCRATCH_DIR", tmp_path / "private")
    client.ROOT.mkdir()

    def capture(_repo: Path, *, mode: str, **_kwargs: Any) -> Any:
        return snapshots.Snapshot(mode, "a" * 40, "d" * 40, "c" * 64, "b" * 40, b"fixture patch")

    monkeypatch.setattr(client, "capture_snapshot", capture)
    monkeypatch.setattr(client, "current_identity", lambda repo, **kw: capture(repo, **kw).identity)
    monkeypatch.setattr(client.Provider, "discover", lambda _log: fake)
    monkeypatch.setattr(client, "scan_snapshot", lambda *_a, **_kw: effects.append("scan"))
    monkeypatch.setattr(client, "publish_snapshot", lambda *_a, **_kw: effects.append("publish"))
    monkeypatch.setattr(client.time, "sleep", lambda _delay: None)
    log = client.RunLog(io.StringIO())
    return client, fake, effects, log


def test_full_gate_and_reuse_reverify_native_evidence_without_second_dispatch(setup: Any) -> None:
    client, fake, effects, log = setup
    assert client.run_gate("worktree", log, client.Signals()) == 0
    assert client.run_gate("staged", log, client.Signals()) == 0
    assert effects == ["scan", "publish"]
    assert fake.calls.count("dispatch") == 1 and fake.calls.count("logs") == 2
    assert fake.calls.count("jobs") >= 4 and fake.calls.count("run") >= 4
    assert fake.inputs["pytest_args_json"] == "[]"
    saved = list(client.CACHE_DIR.glob("*.json"))
    assert len(saved) == 1
    assert set(json.loads(saved[0].read_text())) == {"run_id", "request_id"}
    assert saved[0].stat().st_mode & 0o777 == 0o600


def test_ambiguous_dispatch_reconciles_before_any_retry(setup: Any) -> None:
    client, fake, effects, log = setup
    fake.ambiguous = True
    assert client.run_gate("staged", log, client.Signals()) == 0
    assert fake.calls.count("dispatch") == 1
    assert fake.calls.count("reconcile") == 1 and effects == ["scan", "publish"]


def test_unknown_dispatch_remains_pending_and_does_not_resubmit(setup: Any) -> None:
    client, fake, effects, log = setup
    fake.ambiguous = fake.reconcile_empty = True
    for _ in range(2):
        with pytest.raises(client.GateError, match="unknown|pending"):
            client.run_gate("staged", log, client.Signals())
    assert fake.calls.count("dispatch") == 1
    assert effects == ["scan", "publish"]


def test_native_failure_exit_is_preserved(setup: Any) -> None:
    client, fake, _effects, log = setup
    fake.status, fake.exit_code = "failure", 7
    assert client.run_gate("staged", log, client.Signals()) == 7


def test_success_without_receipt_is_not_a_pass(setup: Any) -> None:
    client, fake, _effects, log = setup
    fake.missing_receipt = True
    with pytest.raises(client.EvidenceError, match="receipt"):
        client.run_gate("staged", log, client.Signals())


def test_source_changed_while_ci_ran_cannot_be_approved(
    setup: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake, _effects, log = setup
    fake.after_logs = lambda: monkeypatch.setattr(client, "current_identity", lambda *_a, **_kw: None)
    with pytest.raises(client.GateError, match="changed"):
        client.run_gate("worktree", log, client.Signals())


def test_repeated_signals_request_one_cancel_and_wait_for_native_terminal(setup: Any) -> None:
    client, fake, _effects, log = setup
    signals = client.Signals()
    fake.status, fake.cancel_signal = "running", signals
    assert client.run_gate("staged", log, signals) == 130
    assert fake.calls.count("cancel") == 1
    assert fake.status == "cancelled" and fake.calls[-1] == "run"


def test_cancel_confirmation_retries_unavailable_jobs_without_losing_interrupt(
    setup: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake, _effects, log = setup
    signals = client.Signals()
    fake.status, fake.cancel_signal = "running", signals
    original = fake.request
    job_polls = 0

    def request(operation: str, *args: str, payload: Any = None) -> Any:
        nonlocal job_polls
        if operation == "jobs":
            job_polls += 1
            if job_polls == 1:
                raise client.ProviderError("temporary native jobs failure")
        return original(operation, *args, payload=payload)

    monkeypatch.setattr(fake, "request", request)
    assert client.run_gate("staged", log, signals) == 130
    assert fake.calls.count("cancel") == 1
    assert job_polls == 2
    assert fake.calls[-1] == "run"


def test_selectors_are_rejected_before_any_provider_or_publish(
    setup: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake, effects, log = setup
    monkeypatch.setattr(client.RunLog, "create", lambda: log)
    assert client.main(["--fast", "-k", "smoke"]) == 2
    assert not fake.calls and not effects


def test_secret_scan_failure_prevents_publication_and_dispatch(
    setup: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake, effects, log = setup

    def refused(*_args: Any, **_kwargs: Any) -> None:
        raise client.GateError("secret scan refused")

    monkeypatch.setattr(client, "scan_snapshot", refused)
    with pytest.raises(client.GateError, match="secret"):
        client.run_gate("staged", log, client.Signals())
    assert not effects and "dispatch" not in fake.calls


def test_cached_success_never_overrides_fresh_native_failure(setup: Any) -> None:
    client, fake, _effects, log = setup
    assert client.run_gate("worktree", log, client.Signals()) == 0
    fake.status, fake.exit_code = "failure", 7
    assert client.run_gate("staged", log, client.Signals()) == 7
    assert fake.calls.count("dispatch") == 1 and fake.calls.count("logs") == 2


@pytest.mark.parametrize("native_terminal", [False, True])
def test_cancel_acknowledgement_is_not_terminal_proof(
    setup: Any, monkeypatch: pytest.MonkeyPatch, native_terminal: bool,
) -> None:
    client, fake, _effects, log = setup
    signals = client.Signals()
    fake.status, fake.cancel_signal = "running", signals
    fake.status = "cancelled" if native_terminal else "running"
    original = fake.request
    ticks = iter(range(0, 10000, 60))
    monkeypatch.setattr(client.time, "monotonic", lambda: float(next(ticks)))

    def request(operation: str, *args: str, payload: Any = None) -> Any:
        if len(fake.calls) > 30:
            pytest.fail("cancellation must be bounded even if terminal run metadata has an active job")
        if operation == "cancel":
            fake.calls.append(operation)
            fake.cancelled = True
            fake.status = "cancelled" if native_terminal else "running"
            return {"cancel_requested": True, "run_id": 42, "request_id": fake.inputs["request_id"]}
        if operation == "jobs":
            fake.calls.append(operation)
            return [dict(fake.job(), status="running")]
        return original(operation, *args, payload=payload)

    monkeypatch.setattr(fake, "request", request)
    with pytest.raises(client.GateError, match="unknown") as raised:
        client.run_gate("staged", log, signals)
    assert raised.value.exit_code == 130
    assert fake.calls.count("cancel") == 1


@pytest.mark.parametrize("phase", ["receipt", "identity"])
def test_late_interrupt_cannot_approve_completed_success(
    setup: Any, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    client, fake, _effects, log = setup
    signals = client.Signals()
    original = client.current_identity

    def identity(*args: Any, **kwargs: Any) -> Any:
        signals.request(signal.SIGINT, None)
        return original(*args, **kwargs)

    if phase == "identity":
        monkeypatch.setattr(client, "current_identity", identity)
    else:
        fake.after_logs = lambda: signals.request(signal.SIGINT, None)

    assert client.run_gate("staged", log, signals) == 130
    assert fake.calls.count("dispatch") == 1
    assert "cancel" not in fake.calls, "the verified completed run needs no cancellation request"


@pytest.mark.parametrize("status,code", [("cancelled", 130), ("failure", 7), ("success", 0)])
def test_explicit_retry_replaces_only_a_verified_terminal_run(
    setup: Any, monkeypatch: pytest.MonkeyPatch, status: str, code: int,
) -> None:
    client, fake, effects, log = setup
    fake.status = status
    fake.exit_code = 7 if status == "failure" else 0
    assert client.run_gate("staged", log, client.Signals()) == code
    previous = dict(fake.inputs)
    original = fake.dispatch

    def completed(payload: dict[str, Any]) -> dict[str, Any]:
        pending = json.loads(next(client.CACHE_DIR.glob("*.json")).read_text())
        assert pending == {"request_id": payload["inputs"]["request_id"], "run_id": None}
        fake.status, fake.exit_code, fake.missing_receipt = "success", 0, False
        return original(payload)

    # An expired successful transcript also has an explicit, bounded recovery path.
    fake.missing_receipt = status == "success"
    monkeypatch.setattr(fake, "dispatch", completed)
    monkeypatch.setattr(client.RunLog, "create", lambda: log)
    assert client.main(["--staged", "--retry"]) == 0
    assert fake.calls.count("dispatch") == 2
    assert effects == ["scan", "publish", "scan", "publish"]
    assert fake.inputs["request_id"] != previous["request_id"]
    assert {key: value for key, value in fake.inputs.items() if key != "request_id"} == {
        key: value for key, value in previous.items() if key != "request_id"
    }
    second = len(fake.calls) - 1 - fake.calls[::-1].index("dispatch")
    assert "jobs" in fake.calls[fake.calls.index("dispatch") + 1:second]


def test_explicit_retry_cannot_replace_an_unknown_pending_dispatch(
    setup: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake, effects, log = setup
    fake.ambiguous = fake.reconcile_empty = True
    with pytest.raises(client.GateError, match="unknown|pending"):
        client.run_gate("staged", log, client.Signals())
    saved = next(client.CACHE_DIR.glob("*.json"))
    before = saved.read_bytes()
    monkeypatch.setattr(client.RunLog, "create", lambda: log)
    assert client.main(["--staged", "--retry"]) == 1
    assert fake.calls.count("dispatch") == 1 and effects == ["scan", "publish"]
    assert saved.read_bytes() == before


@pytest.mark.parametrize("active", ["run", "job"])
def test_explicit_retry_refuses_an_active_cached_run(
    setup: Any, monkeypatch: pytest.MonkeyPatch, active: str,
) -> None:
    client, fake, effects, log = setup
    assert client.run_gate("staged", log, client.Signals()) == 0
    if active == "run":
        fake.status = "running"
    else:
        monkeypatch.setattr(fake, "job", lambda: {
            "id": 77, "run_id": 42, "attempt": 1, "name": "3d full gate", "status": "running",
        })
    saved = next(client.CACHE_DIR.glob("*.json"))
    before = saved.read_bytes()
    monkeypatch.setattr(client.RunLog, "create", lambda: log)
    assert client.main(["--retry", "--staged"]) == 1
    assert fake.calls.count("dispatch") == 1 and effects == ["scan", "publish"]
    assert saved.read_bytes() == before


def test_one_failed_status_poll_does_not_cancel_a_healthy_run(
    setup: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake, _effects, log = setup
    original = fake.request
    unavailable = True

    def request(operation: str, *args: str, payload: Any = None) -> Any:
        nonlocal unavailable
        if operation == "run" and unavailable:
            unavailable = False
            raise client.ProviderError("temporary native status failure")
        return original(operation, *args, payload=payload)

    monkeypatch.setattr(fake, "request", request)
    assert client.run_gate("staged", log, client.Signals()) == 0
    assert fake.calls.count("dispatch") == 1
    assert "cancel" not in fake.calls


def test_legacy_fast_hook_selects_the_commit_index(
    setup: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _fake, _effects, log = setup
    monkeypatch.setenv("GIT_INDEX_FILE", "/fixture/commit-only.index")
    assert client._mode(["--fast"], log) == "staged"
    monkeypatch.delenv("GIT_INDEX_FILE")
    assert client._mode(["--fast"], log) == "staged"
