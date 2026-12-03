#!/usr/bin/env python3
"""Install the repo hook and its Python helper into the common Git directory.

The global dispatcher prefix stays byte-for-byte intact. Different existing
files get a one-time backup, identical installs remain unchanged, and executable
bits are repaired. The adjacent installed helper supports older linked branches.
core.hooksPath is inspected for warnings only; no Git configuration is changed.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

PREFIX = "[install-dev-hooks]"


class InstallError(Exception):
    """The tracked hook or its helper cannot be installed."""


def git(*args: str, root: Path | None = None, required: bool = True) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=required,
    )
    return result.stdout.strip()


def dispatcher_block(existing: bytes) -> bytes:
    block: list[bytes] = []
    started = False
    for line in existing.splitlines(keepends=True):
        if b"global-git-hooks-dispatcher" in line:
            started = True
        if started:
            block.append(line)
            if b"|| exit $?" in line:
                return b"".join(block).rstrip(b"\n") + b"\n"
    return b""


def atomic_write(path: Path, content: bytes, mode: int) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def backup(path: Path) -> None:
    destination = path.with_name(path.name + ".bak")
    if destination.exists():
        print(f"{PREFIX} existing {path.name} differed; {destination} already exists — left it untouched.")
        return
    shutil.copy2(path, destination)
    print(f"{PREFIX} existing {path.name} differed — backed up to {destination}")


def install_file(path: Path, content: bytes, *, executable: bool) -> bool:
    exists = path.is_file()
    mode = stat.S_IMODE(path.stat().st_mode) if exists else 0o644
    if executable:
        mode |= 0o111
    if exists and path.read_bytes() == content:
        path.chmod(mode)
        print(f"{PREFIX} {path} already up to date.")
        return False
    if exists:
        backup(path)
    atomic_write(path, content, mode)
    print(f"{PREFIX} installed {path}")
    return True


def tracked_sources(root: Path) -> tuple[bytes, bytes]:
    directory = root / "scripts" / "hooks"
    paths = [directory / "pre-commit", directory / "pre_commit.py"]
    for path in paths:
        if not path.is_file():
            raise InstallError(f"tracked source missing: {path}")
    return paths[0].read_bytes(), paths[1].read_bytes()


def warn_missing_hooks(value: str, hooks: Path) -> None:
    print(
        f"{PREFIX} WARNING: core.hooksPath={value} does not exist on this machine —\n"
        "  git runs NO hooks from a missing directory, so this gate never fires. Fix with:\n"
        f"    git config core.hooksPath '{hooks}'   (or: git config --unset core.hooksPath)",
        file=sys.stderr,
    )


def warn_foreign_hooks(value: str, hooks: Path) -> None:
    print(
        f"{PREFIX} WARNING: core.hooksPath={value} is set.\n"
        f"  git runs hooks from there, so {hooks / 'pre-commit'} fires ONLY if that path is a\n"
        "  composing dispatcher that re-invokes the repo-local hook. If you use\n"
        "  husky/lefthook/pre-commit, wire 'dev run test' into that tool instead.",
        file=sys.stderr,
    )


def warn_relative_hooks(value: str, root: Path, hooks: Path) -> None:
    count = len(git("worktree", "list", root=root, required=False).splitlines())
    if count > 1:
        message = (
            f"{PREFIX} WARNING: core.hooksPath={value} is RELATIVE and you have linked worktrees.\n"
            "  It is silently BYPASSED in a worktree (.git is a file there), so commits\n"
            f"  there skip the gate. Set it absolute:  git config core.hooksPath '{hooks}'\n"
            f"  — or unset it and let the default/global composer run {hooks / 'pre-commit'}."
        )
    else:
        message = (
            f"{PREFIX} note: core.hooksPath={value} is RELATIVE — fine here, but it\n"
            f"  would be bypassed in a linked worktree. Prefer:  git config core.hooksPath '{hooks}'"
        )
    print(message, file=sys.stderr)


def warn_hooks_path(root: Path, hooks: Path) -> None:
    value = git("config", "--get", "core.hooksPath", root=root, required=False)
    if not value:
        return
    expanded = git("config", "--path", "--get", "core.hooksPath", root=root, required=False)
    if Path(expanded).is_absolute() and not Path(expanded).is_dir():
        warn_missing_hooks(value, hooks)
    elif value.rstrip("/") == str(hooks).rstrip("/"):
        return
    elif value in {".git/hooks", "./.git/hooks"}:
        warn_relative_hooks(value, root, hooks)
    else:
        warn_foreign_hooks(value, hooks)


def install(root: Path) -> None:
    source, helper = tracked_sources(root)  # Validate both before modifying any hook.
    common = Path(git("rev-parse", "--git-common-dir", root=root))
    hooks = (common if common.is_absolute() else root / common) / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    destination = hooks / "pre-commit"
    existing = destination.read_bytes() if destination.is_file() else b""
    block = dispatcher_block(existing)
    if block:
        lines = source.splitlines(keepends=True)
        source = lines[0] + block + b"\n" + b"".join(lines[1:])
    # Publish the helper first, so the new hook never points to a missing file.
    install_file(hooks / "pre_commit.py", helper, executable=False)
    changed = install_file(destination, source, executable=True)
    if changed and block:
        print(f"{PREFIX} preserved the existing global-hooks-dispatcher prefix.")
    warn_hooks_path(root, hooks)
    print(f"{PREFIX} done. The configured repo-dev gate runs on commit "
          "(unless core.hooksPath redirects it — see any warning above).")


def main() -> int:
    try:
        install(Path(git("rev-parse", "--show-toplevel")))
    except subprocess.CalledProcessError as exc:
        print(exc.stderr or str(exc), file=sys.stderr)
        return 1
    except (InstallError, OSError) as exc:
        print(f"{PREFIX} {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
