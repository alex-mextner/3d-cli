"""Full project gate inside the native RunPod job, bound to the captured source tree."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from test_ci_log import RunLog


def _source_matches(root: Path, tree: str) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=root,
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode or result.stdout.strip() != tree:
        return False
    clean = subprocess.run(
        ["git", "diff", "--exit-code", "HEAD", "--"], cwd=root,
        capture_output=True, text=True, timeout=30,
    )
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=root,
        capture_output=True, text=True, timeout=30,
    )
    return clean.returncode == 0 and untracked.returncode == 0 and not untracked.stdout


def _identity(base: str, tree: str, patch: str, phase: str, code: int | None = None) -> None:
    value: dict[str, str | int | None] = {
        "base_sha": base, "tree": tree, "patch_sha256": patch,
        "phase": phase, "exit_code": code,
    }
    print("3D_RUNPOD_GATE " + json.dumps(value, sort_keys=True), flush=True)


def run_gate(root: Path, base: str, tree: str, patch: str) -> int:
    native_root = os.environ.get("RUNPOD_RUN_SYNC_DIRS", "").split(":")[0]
    if os.environ.get("RUNPOD_RUN") != "1" or not native_root or Path(native_root).resolve() != root.resolve():
        print("Refusing the full gate outside the native RunPod workspace.", file=sys.stderr)
        return 2
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (base, tree)) or not re.fullmatch(r"[0-9a-f]{64}", patch):
        print("Invalid source identity.", file=sys.stderr)
        return 2
    if not _source_matches(root, tree):
        print("RunPod source differs from the requested tree; the gate did not run.", file=sys.stderr)
        return 2
    _identity(base, tree, patch, "start")
    env = dict(os.environ, UV_PROJECT_ENVIRONMENT=".venv")
    result = subprocess.run([sys.executable, "tests/run_gate.py"], cwd=root, env=env)
    if not _source_matches(root, tree):
        print("Source changed during the gate; this result cannot approve the captured tree.", file=sys.stderr)
        return 2
    _identity(base, tree, patch, "finish", result.returncode)
    return result.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--patch-sha256", required=True)
    args = parser.parse_args(argv)
    log = RunLog.create()
    log.record("start", f"RunPod full-gate log: {log.path}")
    code = 1
    try:
        code = run_gate(Path(__file__).resolve().parents[1], args.base, args.tree, args.patch_sha256)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.record("error", f"Gate source verification failed: {type(exc).__name__}")
    finally:
        log.record("finish", f"RunPod full gate exited {code}; log: {log.path}")
        log.close()
    return code if code else int(log.failed)


if __name__ == "__main__":
    raise SystemExit(main())
