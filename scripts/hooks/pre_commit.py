#!/usr/bin/env python3
"""Run the configured repo gate once, using the commit's selected source snapshot.

The installed helper sits beside the shared hook, so older linked worktrees do
not need this new source file. New branches select the native RunPod adapter with
--staged; legacy branches retain their supported --fast/full-gate behavior.
The readonly dev probe chooses a runner before execution. A gate's exit 2/127
is a real failure, never permission to run the same gate a second time.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NoReturn


class HookError(Exception):
    """The configured gate cannot be started safely."""


def gate_args(root: Path) -> list[str]:
    if (root / "scripts" / "test_runpod.py").is_file():
        return ["--staged"]
    legacy = root / "tests" / "run_gate.py"
    if legacy.is_file() and 'FAST_FLAG = "--fast"' in legacy.read_text(encoding="utf-8"):
        return ["--fast"]
    return []


def rig_script(root: Path) -> str:
    path = root / "rig.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HookError(f"failed to read {path}: {exc}") from exc
    try:
        import yaml
    except ImportError as exc:
        raise HookError("PyYAML is required to read rig.yaml; run `uv sync --extra dev` first.") from exc
    try:
        rig = yaml.safe_load(text)
    except Exception as exc:
        raise HookError(f"failed to parse {path}: {exc}") from exc
    scripts = rig.get("scripts") if isinstance(rig, dict) else None
    script = scripts.get("test") if isinstance(scripts, dict) else None
    if not isinstance(script, str) or not script.strip():
        raise HookError("rig.yaml must define a non-empty scripts.test command.")
    return script


def run_gate(root: Path) -> NoReturn:
    print("=== 3d-cli pre-commit: configured lint, test and type gate ===", flush=True)
    args = gate_args(root)
    dev = shutil.which("dev")
    if dev and subprocess.run(
        [dev, "has-script", "--repo-only", "test"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    ).returncode == 0:
        command = [dev, "run", "--repo-only", "test"]
        if args:
            command.extend(["--", *args])
        # exec preserves every real gate exit, including 2, 127 and signals.
        os.execv(dev, command)
    reason = "could not resolve repo-local scripts.test" if dev else "not found"
    print(f"[pre-commit] dev CLI {reason}; falling back to rig.yaml scripts.test.", file=sys.stderr)
    script = rig_script(root)
    suffix = shlex.join(args)
    print(f"[pre-commit] running rig.yaml scripts.test fallback {suffix}".rstrip() + ".", flush=True)
    os.execv("/bin/sh", ["/bin/sh", "-c", f"{script} {suffix}".rstrip()])


def main() -> int:
    try:
        run_gate(Path.cwd())
    except (HookError, OSError, UnicodeError) as exc:
        print(f"[pre-commit] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
