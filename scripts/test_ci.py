#!/usr/bin/env python3
"""Run the fixed full gate in genuine CI for an immutable Git snapshot."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any, cast

from test_ci_log import RunLog
from test_ci_provider import Provider, ProviderError
from test_ci_publish import publish_snapshot, scan_snapshot
from test_ci_receipt import GATE_ARGV as GATE_ARGV
from test_ci_receipt import EvidenceError, object_value, positive, verify_run
from test_ci_run import NativeRun, Signals
from test_ci_store import TRUSTED_FILES as TRUSTED_FILES
from test_ci_store import GateError, RequestCache, inputs_for, trusted_main
from test_snapshot import Mode, Snapshot, SnapshotError, capture_snapshot, current_identity

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = Path(os.environ.get(
    "THREED_CI_CACHE_DIR",
    str(Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "3d-cli" / "test-ci"),
))
SCRATCH_DIR = CACHE_DIR / "scratch"

USAGE = """Usage: python3 scripts/test_ci.py [--staged] [--fast] [--retry]

Run the fixed full 3d test gate in the released native CI snapshot workflow.
Default: current worktree versions of tracked and explicitly staged paths.
New files must be staged deliberately; other untracked files are never captured.
--staged: capture only Git's selected index (used by the normal pre-commit hook).
--fast: legacy hook compatibility; selects the index and still runs the full gate.
--retry: request a replacement only after the previous run and its jobs are terminal.
Example: dev run test -- --staged --retry
Pytest selectors and other arguments are rejected before publication.
No local heavy-test fallback is available. A completed identical run is reused only
after fresh native status, exact-attempt receipt, and current-source verification.
The native job has a 90-minute timeout; this client allows 30 minutes for scheduling.
Progress and the full returned CI transcript are saved to a private UTF-8 /tmp log.
The base HEAD must already be public in alex-mextner/3d-cli. This gate publishes
text-only source patches; binary/custom-diff changes require another reviewed workflow.
"""


def _ready(signals: Signals, log: RunLog) -> None:
    if signals.first is not None:
        raise GateError("Interrupted before dispatch; no new CI job was requested.", 128 + signals.first)
    if log.failed:
        raise GateError("The private output log is unavailable; no new CI job was requested.")


def _reconcile(provider: Provider, workflow_sha: str, inputs: dict[str, str]) -> int:
    result = object_value(provider.request(
        "reconcile", payload={"workflow_sha": workflow_sha, "request_id": inputs["request_id"]},
    ), "CI reconciliation")
    runs = result.get("runs")
    if not isinstance(runs, list) or len(runs) != 1:
        raise GateError(
            f"Dispatch outcome remains unknown or pending for request {inputs['request_id']}; "
            "the saved request will be reconciled, never submitted again blindly. "
            "Resolve the provider error shown in the private adapter log and rerun the same command. "
            "If zero matching runs persist, this client has no force-reset or proof-of-no-submission operation.",
        )
    return verify_run(runs[0], inputs, workflow_sha)["id"]


def _dispatch(provider: Provider, workflow_sha: str, inputs: dict[str, str], log: RunLog) -> int:
    try:
        result = object_value(provider.request(
            "dispatch", payload={"workflow_sha": workflow_sha, "inputs": inputs},
        ), "CI dispatch")
        if result.get("workflow_sha") != workflow_sha or result.get("inputs") != inputs:
            raise EvidenceError("Dispatch acknowledgement belongs to a different snapshot.")
        return positive(result.get("id"), "Dispatched run ID")
    except (ProviderError, EvidenceError) as exc:
        log.record("dispatch", f"Response unavailable or ambiguous: {exc}; reconciling the saved request.")
        return _reconcile(provider, workflow_sha, inputs)


def _existing(
    saved: dict[str, Any], provider: Provider, workflow_sha: str, snapshot: Snapshot,
    cache: RequestCache, log: RunLog,
) -> tuple[int, dict[str, str]]:
    inputs = inputs_for(snapshot, saved["request_id"])
    run_id = saved["run_id"]
    if run_id is None:
        run_id = _reconcile(provider, workflow_sha, inputs)
        cache.save(inputs["request_id"], run_id)
    log.record("reuse", f"Saved native run {run_id}; verifying provider evidence again before accepting any result.")
    return run_id, inputs


def _new(
    provider: Provider, workflow_sha: str, snapshot: Snapshot, cache: RequestCache,
    log: RunLog, signals: Signals,
) -> tuple[int, dict[str, str]]:
    _ready(signals, log)
    scan_snapshot(ROOT, snapshot, SCRATCH_DIR, log)
    _ready(signals, log)
    publish_snapshot(snapshot, log)
    _ready(signals, log)
    inputs = inputs_for(snapshot, uuid.uuid4().hex)
    cache.save(inputs["request_id"], None)
    log.record("dispatch", f"Saved pending request {inputs['request_id']} for tree {snapshot.expected_tree}.")
    run_id = _dispatch(provider, workflow_sha, inputs, log)
    cache.save(inputs["request_id"], run_id)
    return run_id, inputs


def _select(
    provider: Provider, workflow_sha: str, snapshot: Snapshot, log: RunLog, signals: Signals,
    *, retry: bool = False,
) -> tuple[int, dict[str, str]]:
    cache = RequestCache(CACHE_DIR, snapshot, workflow_sha)
    with cache.locked():
        saved = cache.load()
        if saved is not None:
            run_id, inputs = _existing(saved, provider, workflow_sha, snapshot, cache, log)
            if not retry:
                return run_id, inputs
            NativeRun(provider, run_id, inputs, workflow_sha, log, signals).confirm_terminal()
            log.record("retry", f"Explicitly replacing completed run {run_id}; request {inputs['request_id']}.")
        return _new(provider, workflow_sha, snapshot, cache, log, signals)


def _source_check(signals: Signals) -> None:
    if signals.first is not None:
        raise GateError("Interrupted during source capture; the current source cannot be approved.", 128 + signals.first)


def run_gate(mode: Mode, log: RunLog, signals: Signals, *, retry: bool = False) -> int:
    _ready(signals, log)
    check = partial(_source_check, signals)
    snapshot = capture_snapshot(ROOT, mode=mode, scratch_dir=SCRATCH_DIR, check=check)
    log.record("snapshot", f"Mode {mode}; base {snapshot.base_sha}; tree {snapshot.expected_tree}; patch SHA256 {snapshot.patch_sha256}.")
    provider = Provider.discover(log)
    workflow_sha = trusted_main(provider.request("main"))
    run_id, inputs = _select(provider, workflow_sha, snapshot, log, signals, retry=retry)
    code = NativeRun(provider, run_id, inputs, workflow_sha, log, signals).wait()
    if code:
        return code
    if current_identity(ROOT, mode=mode, scratch_dir=SCRATCH_DIR, check=check) != snapshot.identity:
        raise GateError("The selected source changed while CI ran; this result cannot approve the current code.")
    if signals.first is not None:
        log.record("interrupted", "The native run completed, but a recorded interrupt prevents local approval.")
        return 128 + signals.first
    return 1 if log.failed else 0


def _mode(argv: Sequence[str], log: RunLog) -> Mode | None:
    if any(arg not in {"--staged", "--fast", "--retry", "--help", "-h"} for arg in argv):
        raise GateError("Only --staged, --fast, --retry and --help are supported; pytest selectors cannot change the fixed full CI gate.", 2)
    if "--help" in argv or "-h" in argv:
        log.output(USAGE)
        return None
    if "--fast" in argv:
        log.record("selection", "--fast selects the commit index for legacy hooks; CI still runs the complete gate.")
    return cast(Mode, "staged" if "--staged" in argv or "--fast" in argv else "worktree")


def main(argv: Sequence[str] | None = None) -> int:
    started = time.monotonic()
    log = RunLog.create()
    code = 1
    signals = Signals()
    log.record("start", f"Fixed native CI snapshot gate; log={log.path}")
    try:
        selected = sys.argv[1:] if argv is None else argv
        mode = _mode(selected, log)
        with signals:
            code = 0 if mode is None else run_gate(mode, log, signals, retry="--retry" in selected)
    except GateError as exc:
        code = exc.exit_code
        log.record("refused", str(exc))
    except (SnapshotError, ProviderError, EvidenceError, OSError, subprocess.TimeoutExpired) as exc:
        log.record("failed", f"{type(exc).__name__}: {exc}")
    finally:
        if signals.first is not None:
            code = 128 + signals.first
        log.record("complete", f"exit={code}; elapsed={time.monotonic() - started:.1f}s; log={log.path}")
        log.close()
    return code or (1 if log.failed else 0)


if __name__ == "__main__":
    raise SystemExit(main())
