#!/usr/bin/env python3
"""Copy the agent-tools `agenttools_subscriptions` package into `lib/vendor/` and stamp where it came from.

WHY VENDORED: 3d-cli's CI (GitHub Actions) cannot reach the private agent-tools repository and its public
  mirror lags, so the shared library is committed here as a verbatim copy. agent-tools stays the single
  source of truth: never edit `lib/vendor/agenttools_subscriptions/` by hand, change it in agent-tools and
  run this script. `tests/test_agenttools_vendor.py` fails when the copy differs from the stamped commit.

USAGE:
  scripts/sync_agenttools_subscriptions.py [--source AGENT_TOOLS_CHECKOUT]   copy + rewrite lib/vendor/VERSION
  scripts/sync_agenttools_subscriptions.py --check [--source ...]            exit 1 when the copy differs

WHAT IS COPIED: `*.py`, `README.md`, `py.typed` of `<checkout>/lib/agenttools_subscriptions` (not the `agent-sub`
  launcher nor the package's pyproject). A checkout whose package directory has uncommitted changes is
  stamped `<sha>+dirty`: such a stamp cannot be verified from git history, so re-sync after the commit lands.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

PACKAGE = "agenttools_subscriptions"
SOURCE_SUBDIR = f"lib/{PACKAGE}"
REPO = Path(__file__).resolve().parent.parent
VENDOR_DIR = REPO / "lib" / "vendor"
PACKAGE_DIR = VENDOR_DIR / PACKAGE
STAMP = VENDOR_DIR / "VERSION"
CANDIDATES = ("~/dev/agent-tools", "~/xp/agent-tools")
STAMP_SHA = re.compile(r"^agent-tools-commit: ([0-9a-f]{40})(\+dirty)?$", re.MULTILINE)
STAMP_VERSION = re.compile(r"^package-version: (\S+)$", re.MULTILINE)


def is_vendored(rel: str) -> bool:
    """A package file that is copied (importable code, docs, the typing marker)."""
    parts = rel.split("/")
    return "__pycache__" not in parts and (rel.endswith(".py") or rel in ("README.md", "py.typed"))


def git(checkout: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True).stdout


def source_tree(checkout: Path) -> dict[str, bytes]:
    """The vendored files of a checkout's working tree: relative name -> bytes."""
    root = checkout / SOURCE_SUBDIR
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and is_vendored(str(p.relative_to(root)))}


def commit_tree(checkout: Path, sha: str) -> dict[str, bytes]:
    """The vendored files as committed at `sha`."""
    names = git(checkout, "ls-tree", "-r", "--name-only", sha, "--", SOURCE_SUBDIR).decode().split("\n")
    prefix = SOURCE_SUBDIR + "/"
    return {n[len(prefix):]: git(checkout, "show", f"{sha}:{n}") for n in names
            if n.startswith(prefix) and is_vendored(n[len(prefix):])}


def vendored_tree() -> dict[str, bytes]:
    return {str(p.relative_to(PACKAGE_DIR)): p.read_bytes() for p in sorted(PACKAGE_DIR.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts}


def package_version(checkout: Path) -> str:
    text = (checkout / SOURCE_SUBDIR / "pyproject.toml").read_text(encoding="utf-8")
    found = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not found:
        raise SystemExit(f"no `version = ...` in {checkout / SOURCE_SUBDIR / 'pyproject.toml'}")
    return found.group(1)


def stamp_text(checkout: Path) -> str:
    sha = git(checkout, "rev-parse", "HEAD").decode().strip()
    dirty = bool(git(checkout, "status", "--porcelain", "--", SOURCE_SUBDIR).strip())
    return (f"package: {PACKAGE}\npackage-version: {package_version(checkout)}\n"
            f"agent-tools-commit: {sha}{'+dirty' if dirty else ''}\n"
            f"source: {SOURCE_SUBDIR} of agent-tools (copied verbatim by scripts/sync_agenttools_subscriptions.py)\n")


def find_checkout(explicit: str | None, candidates: Iterable[str] = CANDIDATES) -> Path | None:
    """`explicit`, else the first usual location that holds the package."""
    for raw in [explicit] if explicit else candidates:
        path = Path(raw).expanduser()
        if (path / SOURCE_SUBDIR).is_dir():
            return path
    return None


def with_worktrees(paths: Iterable[Path]) -> list[Path]:
    """`paths` that are directories, each followed by its linked git worktrees (a library that is still on a
    branch lives in one of them)."""
    out: list[Path] = []
    for path in paths:
        if not path.is_dir():
            continue
        out.append(path)
        listing = subprocess.run(["git", "-C", str(path), "worktree", "list", "--porcelain"], capture_output=True,
                                 text=True)
        out += [Path(line[len("worktree "):]) for line in listing.stdout.splitlines()
                if line.startswith("worktree ") and Path(line[len("worktree "):]) != path]
    return out


def differences(want: dict[str, bytes], have: dict[str, bytes]) -> list[str]:
    return ([f"missing in lib/vendor: {n}" for n in sorted(want.keys() - have.keys())]
            + [f"not in agent-tools: {n}" for n in sorted(have.keys() - want.keys())]
            + [f"differs: {n}" for n in sorted(want.keys() & have.keys()) if want[n] != have[n]])


def sync(checkout: Path) -> None:
    files = source_tree(checkout)
    PACKAGE_DIR.mkdir(parents=True, exist_ok=True)
    for stale in set(vendored_tree()) - set(files):
        (PACKAGE_DIR / stale).unlink()
    for name, data in files.items():
        target = PACKAGE_DIR / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    STAMP.write_text(stamp_text(checkout), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", help="agent-tools checkout (default: ~/dev/agent-tools, then ~/xp/agent-tools)")
    ap.add_argument("--check", action="store_true", help="only compare; exit 1 when lib/vendor differs")
    args = ap.parse_args(argv)
    checkout = find_checkout(args.source)
    if checkout is None:
        print(f"no agent-tools checkout with {SOURCE_SUBDIR} found; pass --source", file=sys.stderr)
        return 2
    if args.check:
        bad = differences(source_tree(checkout), vendored_tree())
        print("\n".join(bad) if bad else f"lib/vendor matches {checkout}")
        return 1 if bad else 0
    sync(checkout)
    print(f"synced {len(vendored_tree())} files from {checkout}\n{STAMP.read_text(encoding='utf-8')}", end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
