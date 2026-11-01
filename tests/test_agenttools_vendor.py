"""`lib/vendor/agenttools_subscriptions` is a verbatim copy of agent-tools' library (Refs #703).

3d-cli's CI cannot reach the private agent-tools repository, so the library is committed here and
`scripts/sync_agenttools_subscriptions.py` refreshes it. These tests keep the copy honest: the stamp
`lib/vendor/VERSION` names the agent-tools commit it came from, and the files must equal that commit
(checked whenever an agent-tools checkout that has the commit exists on this machine; skipped otherwise,
e.g. in CI). The sync script itself is exercised against a throw-away git repository.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sync_agenttools_subscriptions.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sync_agenttools_subscriptions", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync = load_script()


def stamp() -> tuple[str, bool, str]:
    text = sync.STAMP.read_text(encoding="utf-8")
    sha, version = sync.STAMP_SHA.search(text), sync.STAMP_VERSION.search(text)
    assert sha and version, f"lib/vendor/VERSION is not a stamp written by the sync script:\n{text}"
    return sha.group(1), bool(sha.group(2)), version.group(1)


def has_commit(checkout: Path, sha: str) -> bool:
    return subprocess.run(["git", "-C", str(checkout), "cat-file", "-e", f"{sha}^{{commit}}"],
                          capture_output=True).returncode == 0


def test_the_stamp_names_the_agent_tools_commit_and_package_version() -> None:
    sha, _, version = stamp()
    assert re.fullmatch(r"[0-9a-f]{40}", sha) and re.fullmatch(r"\d+\.\d+\.\d+", version)


def test_only_library_files_are_vendored_and_the_package_is_complete() -> None:
    names = set(sync.vendored_tree())
    assert {"__init__.py", "README.md", "py.typed", "omp_live.py", "registry.py", "state.py", "spawner.py"} <= names
    assert all(sync.is_vendored(n) for n in names), sorted(n for n in names if not sync.is_vendored(n))


def test_the_copy_equals_the_stamped_agent_tools_commit() -> None:
    sha, dirty, _ = stamp()
    candidates = sync.with_worktrees(Path(c).expanduser() for c in sync.CANDIDATES)
    found = [c for c in candidates if has_commit(c, sha) and (not dirty or (c / sync.SOURCE_SUBDIR).is_dir())]
    if not found:
        pytest.skip(f"no agent-tools checkout on this machine has commit {sha[:10]}")
    if dirty:
        # a stamp taken before the library commit landed: only a checkout whose working tree still holds it can say
        bad = sync.differences(sync.source_tree(found[0]), sync.vendored_tree())
    else:
        bad = sync.differences(sync.commit_tree(found[0], sha), sync.vendored_tree())
    assert not bad, "lib/vendor drifted from agent-tools; run scripts/sync_agenttools_subscriptions.py:\n" + "\n".join(bad)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


@pytest.fixture()
def fake_agent_tools(tmp_path: Path) -> Path:
    repo = tmp_path / "agent-tools"
    pkg = repo / sync.SOURCE_SUBDIR
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (pkg / "README.md").write_text("# lib\n", encoding="utf-8")
    (pkg / "py.typed").write_text("", encoding="utf-8")
    (pkg / "agent-sub").write_text("#!/bin/sh\n", encoding="utf-8")
    (pkg / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "lib")
    return repo


@pytest.fixture()
def vendor_into(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "vendor"
    monkeypatch.setattr(sync, "VENDOR_DIR", root)
    monkeypatch.setattr(sync, "PACKAGE_DIR", root / sync.PACKAGE)
    monkeypatch.setattr(sync, "STAMP", root / "VERSION")
    return root


def test_sync_copies_the_library_files_only_and_stamps_the_commit(fake_agent_tools: Path, vendor_into: Path) -> None:
    sync.sync(fake_agent_tools)
    assert sorted(sync.vendored_tree()) == ["README.md", "__init__.py", "py.typed"]
    head = subprocess.run(["git", "-C", str(fake_agent_tools), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    assert (vendor_into / "VERSION").read_text(encoding="utf-8").splitlines()[:3] == [
        f"package: {sync.PACKAGE}", "package-version: 1.2.3", f"agent-tools-commit: {head}"]
    assert sync.differences(sync.commit_tree(fake_agent_tools, head), sync.vendored_tree()) == []


def test_sync_removes_files_agent_tools_no_longer_has_and_check_sees_drift(fake_agent_tools: Path,
                                                                           vendor_into: Path) -> None:
    sync.sync(fake_agent_tools)
    (vendor_into / sync.PACKAGE / "stale.py").write_text("old\n", encoding="utf-8")
    (vendor_into / sync.PACKAGE / "__init__.py").write_text("X = 2\n", encoding="utf-8")
    assert sync.main(["--check", "--source", str(fake_agent_tools)]) == 1
    assert sync.main(["--source", str(fake_agent_tools)]) == 0
    assert sync.main(["--check", "--source", str(fake_agent_tools)]) == 0
    assert "stale.py" not in sync.vendored_tree()


def test_an_uncommitted_library_is_stamped_dirty(fake_agent_tools: Path, vendor_into: Path) -> None:
    (fake_agent_tools / sync.SOURCE_SUBDIR / "__init__.py").write_text("X = 3\n", encoding="utf-8")
    sync.sync(fake_agent_tools)
    assert sync.STAMP_SHA.search(sync.STAMP.read_text(encoding="utf-8")).group(2) == "+dirty"  # type: ignore[union-attr]
