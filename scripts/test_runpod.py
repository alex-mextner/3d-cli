#!/usr/bin/env python3
"""Run the full project gate through the installed native RunPod runner."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import uuid
from dataclasses import asdict
from pathlib import Path

from test_ci_log import RunLog
from test_runpod_source import export_tree
from test_runpod_transport import Signals, run_native, stop_owned_pod
from test_snapshot import Snapshot, SnapshotError, capture_snapshot, current_identity

REMOTE_TIMEOUT = 5100
LOCAL_TIMEOUT = REMOTE_TIMEOUT + 1200
APT_PACKAGES = "openscad,imagemagick,shellcheck,tesseract-ocr,tesseract-ocr-rus,mtools,xz-utils,nodejs,xvfb,xauth"


def options(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Examples: dev run test; dev run test -- --staged; dev run test -- --staged --rerun",
    )
    parser.add_argument("--staged", "--fast", dest="staged", action="store_true",
                        help="test the selected commit index; --fast is a compatibility alias and still runs every check")
    parser.add_argument("--rerun", action="store_true", help="request a fresh native run instead of its identical-source cache")
    return parser.parse_args(argv)


def native_runner(root: Path) -> Path:
    found = shutil.which("runpod-run")
    if not found:
        raise RuntimeError("Install the supported runpod-offload skill through Rig; runpod-run is unavailable.")
    runner = Path(found).resolve()
    if not runner.is_file() or runner.is_relative_to(root.resolve()):
        raise RuntimeError("runpod-run must resolve to the trusted installation outside the source repository.")
    return runner


def native_command(runner: Path, snapshot: Snapshot, name: str, *, rerun: bool) -> list[str]:
    command = [
        str(runner), "--name", name, "--cpu", "cpu3g-4", "--no-python",
        "--apt", APT_PACKAGES, "--timeout", str(REMOTE_TIMEOUT),
    ]
    if rerun:
        command.append("--rerun")
    return [*command, "--", "uv", "run", "--frozen", "--python", "3.11", "--extra", "dev", "python",
            "scripts/test_runpod_remote.py", "--base", snapshot.base_sha,
            "--tree", snapshot.expected_tree, "--patch-sha256", snapshot.patch_sha256]


def _completed(output: str, snapshot: Snapshot, code: int) -> bool:
    expected = {
        "base_sha": snapshot.base_sha, "tree": snapshot.expected_tree,
        "patch_sha256": snapshot.patch_sha256, "phase": "finish", "exit_code": code,
    }
    for line in reversed(output.splitlines()):
        if line.startswith("3D_RUNPOD_GATE "):
            try:
                return json.loads(line.removeprefix("3D_RUNPOD_GATE ")) == expected
            except (ValueError, TypeError):
                return False
    return False


def _cache() -> Path:
    configured = os.environ.get("THREED_RUNPOD_CACHE_DIR")
    base = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
    cache = Path(configured) if configured else base / "3d-cli" / "runpod-gate"
    cache = cache.expanduser().resolve()
    cache.mkdir(parents=True, mode=0o700, exist_ok=True)
    return cache


def _pod_name() -> str:
    host = re.sub(r"[^A-Za-z0-9]", "-", socket.gethostname().split(".")[0]).lower() or "host"
    return f"rr-{host}-3d-gate-{uuid.uuid4().hex[:16]}"


def _execute(root: Path, cache: Path, snapshot: Snapshot, args: argparse.Namespace,
             runner: Path, log: RunLog, signals: Signals) -> int:
    key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    name = _pod_name()
    destination = cache / f"source-{key}-{snapshot.expected_tree}"
    lock_path = cache / f"source-{key}-{snapshot.expected_tree}.lock"
    with lock_path.open("a", encoding="utf-8") as lock:
        lock_path.chmod(0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("This source snapshot is already being tested; wait for its existing run.") from exc
        export_tree(root, snapshot, destination)
        try:
            if signals.first is not None:
                return 128 + signals.first
            return _invoke(runner, snapshot, name, destination, args.rerun, log, signals)
        finally:
            shutil.rmtree(destination)


def _invoke(runner: Path, snapshot: Snapshot, name: str, destination: Path,
            rerun: bool, log: RunLog, signals: Signals) -> int:
    code = 1
    output = ""
    log.record("run", f"Native RunPod full gate; owned pod name {name}; timeout {REMOTE_TIMEOUT}s.")
    try:
        code, output = run_native(
            native_command(runner, snapshot, name, rerun=rerun), cwd=destination,
            log=log, timeout=LOCAL_TIMEOUT, signals=signals,
        )
    finally:
        cleanup_ok = stop_owned_pod(runner, name, destination, log)
    if signals.first is not None:
        return 128 + signals.first
    if not cleanup_ok:
        return code or 1
    if not _completed(output, snapshot, code):
        log.record("result", "No matching remote full-gate completion record; this source remains unverified.")
        return code or 1
    return code


def _run(root: Path, args: argparse.Namespace, log: RunLog, signals: Signals) -> int:
    runner = native_runner(root)
    cache = _cache()
    if cache.is_relative_to(root) or root.is_relative_to(cache):
        raise SnapshotError("RunPod snapshot cache must be outside the source repository.")
    mode = "staged" if args.staged else "worktree"
    snapshot = capture_snapshot(root, mode=mode, scratch_dir=cache)
    log.record("source", json.dumps(asdict(snapshot.identity), sort_keys=True))
    code = _execute(root, cache, snapshot, args, runner, log, signals)
    if current_identity(root, mode=mode, scratch_dir=cache) != snapshot.identity:
        log.record("source", "The selected source changed during the run; the result does not approve the current source.")
        return code or 1
    return code


def main(argv: list[str] | None = None) -> int:
    log = RunLog.create()
    log.record("start", f"Full-gate command; log={log.path}")
    code = 1
    with Signals() as signals:
        try:
            args = options(sys.argv[1:] if argv is None else argv)
            code = _run(Path(__file__).resolve().parents[1], args, log, signals)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 1
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            log.record("error", str(exc))
        finally:
            if signals.first is not None:
                code = 128 + signals.first
            log.record("finish", f"exit={code} log={log.path}")
            log.close()
    return code if code else int(log.failed)


if __name__ == "__main__":
    raise SystemExit(main())
