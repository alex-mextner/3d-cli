"""Source publication uses the normal scanner on a private tree and pins GitHub."""
from __future__ import annotations

import base64
import importlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from test_ci_snapshot import git, index_bytes
from test_ci_snapshot import repo as repo

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: Path) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    module = importlib.import_module("test_ci_publish")
    config = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    hook = config / "git/global-hooks.d/pre-commit/10-secret-scan"
    hook.parent.mkdir(parents=True)
    hook.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, subprocess\n"
        "index = pathlib.Path(os.environ['GIT_INDEX_FILE'])\n"
        "patch = subprocess.check_output(['git', 'diff', '--cached', '--binary']).decode()\n"
        "value = {'patch': patch, 'index': str(index), 'mode': index.stat().st_mode & 0o777}\n"
        "pathlib.Path(os.environ['SCAN_REPORT']).write_text(json.dumps(value))\n"
        "raise SystemExit(int(os.environ.get('SCAN_EXIT', '0')))\n",
    )
    hook.chmod(0o700)
    monkeypatch.setenv("SCAN_REPORT", str(tmp_path / "scan.json"))
    real_which = module.shutil.which
    monkeypatch.setattr(module.shutil, "which", lambda name: "/fake/gitleaks" if name == "gitleaks" else real_which(name))
    return module


@pytest.mark.parametrize("mode", ["staged", "worktree"])
def test_scanner_receives_exact_private_snapshot_and_preserves_original_index(
    publication: ModuleType, repo: Path, tmp_path: Path, mode: str,
) -> None:
    snapshots = importlib.import_module("test_snapshot")
    (repo / "file.txt").write_text("staged source\n")
    git(repo, "add", "file.txt")
    (repo / "file.txt").write_text("working source\n")
    selected = snapshots.capture_snapshot(repo, mode=mode, scratch_dir=tmp_path / "private")
    before = index_bytes(repo)
    (repo / "file.txt").write_text("edited after capture\n")

    publication.scan_snapshot(repo, selected, tmp_path / "private", publication.RunLog(io.StringIO()))

    recorded = json.loads((tmp_path / "scan.json").read_text())
    wanted = "staged source" if mode == "staged" else "working source"
    assert wanted in recorded["patch"] and "edited after capture" not in recorded["patch"]
    assert recorded["mode"] == 0o600
    assert Path(recorded["index"]) != repo / ".git/index"
    assert index_bytes(repo) == before and not list((tmp_path / "private").iterdir())


def test_missing_scanner_and_mismatched_scan_policy_refuse_publication(
    publication: ModuleType, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = importlib.import_module("test_snapshot")
    selected = snapshots.capture_snapshot(repo, scratch_dir=tmp_path / "private")
    (repo / ".gitleaks.toml").write_text("title = 'different policy'\n")
    with pytest.raises(publication.GateError, match="scan policy"):
        publication.scan_snapshot(repo, selected, tmp_path / "private", publication.RunLog(io.StringIO()))
    assert not (tmp_path / "scan.json").exists()
    monkeypatch.setattr(publication.shutil, "which", lambda _name: None)
    with pytest.raises(publication.GateError, match="required"):
        publication.scan_snapshot(repo, selected, tmp_path / "private", publication.RunLog(io.StringIO()))


def test_scanner_failure_preserves_its_code_and_cleans_private_index(
    publication: ModuleType, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = importlib.import_module("test_snapshot")
    (repo / "file.txt").write_text("changed\n")
    selected = snapshots.capture_snapshot(repo, scratch_dir=tmp_path / "private")
    before = index_bytes(repo)
    monkeypatch.setenv("SCAN_EXIT", "5")
    with pytest.raises(publication.GateError) as raised:
        publication.scan_snapshot(repo, selected, tmp_path / "private", publication.RunLog(io.StringIO()))
    assert raised.value.exit_code == 5
    assert index_bytes(repo) == before and not list((tmp_path / "private").iterdir())


def test_public_blob_transport_pins_host_and_exact_patch_without_refs(
    publication: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = importlib.import_module("test_snapshot")
    selected = snapshots.Snapshot("staged", "a" * 40, "b" * 40, "c" * 64, "d" * 40, b"binary\x00patch")
    calls: list[tuple[list[str], Any]] = []

    def execute(argv: list[str], payload: Any = None) -> subprocess.CompletedProcess[str]:
        calls.append((argv, payload))
        digest = selected.base_sha if payload is None else selected.patch_blob_sha
        return subprocess.CompletedProcess(argv, 0, json.dumps({"sha": digest}), "")

    monkeypatch.setenv("GH_HOST", "unrelated.example.invalid")
    monkeypatch.setattr(publication, "execute", execute)
    publication.publish_snapshot(selected, publication.RunLog(io.StringIO()))
    assert len(calls) == 2
    assert all(argv[:4] == ["gh", "api", "--hostname", "github.com"] for argv, _payload in calls)
    assert calls[0][0][4] == f"repos/alex-mextner/3d-cli/git/commits/{selected.base_sha}"
    assert calls[1][0][4:] == ["repos/alex-mextner/3d-cli/git/blobs", "--method", "POST", "--input", "-"]
    assert calls[1][1] == {"encoding": "base64", "content": base64.b64encode(selected.patch_bytes).decode("ascii")}
    assert os.environ["GH_HOST"] == "unrelated.example.invalid"


def test_changed_binary_is_refused_before_the_normal_scan_hook(
    publication: ModuleType, repo: Path, tmp_path: Path,
) -> None:
    snapshots = importlib.import_module("test_snapshot")
    (repo / "new.bin").write_bytes(b"ordinary fixture\x00binary bytes")
    git(repo, "add", "new.bin")
    selected = snapshots.capture_snapshot(repo, mode="staged", scratch_dir=tmp_path / "private")
    before = index_bytes(repo)
    with pytest.raises(publication.GateError, match="Binary|binary"):
        publication.scan_snapshot(repo, selected, tmp_path / "private", publication.RunLog(io.StringIO()))
    assert not (tmp_path / "scan.json").exists()
    assert index_bytes(repo) == before


@pytest.mark.parametrize("data", [b"ordinary\x00bytes", b"invalid\xff", b"control\x01byte"])
def test_raw_nontext_blob_refuses_even_when_a_diff_could_hide_it(
    publication: ModuleType, data: bytes,
) -> None:
    class SelectedBlob:
        def run(self, *args: str) -> bytes:
            if args[0] == "ls-files":
                return b"100644 " + b"a" * 40 + b" 0\tselected.txt\x00"
            if args[0] == "check-attr":
                return b"selected.txt\x00diff\x00unspecified\x00"
            assert args == ("cat-file", "blob", "a" * 40)
            return data

        def text(self, *args: str) -> str:
            assert args == ("cat-file", "-s", "a" * 40)
            return str(len(data))

    with pytest.raises(publication.GateError, match="text|binary"):
        publication._text_blob(SelectedBlob(), "selected.txt", 1024)


def test_unavailable_public_base_refuses_before_any_post_with_actionable_reason(
    publication: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = importlib.import_module("test_snapshot")
    selected = snapshots.Snapshot("staged", "a" * 40, "b" * 40, "c" * 64, "d" * 40, b"text patch")
    calls: list[list[str]] = []

    def execute(argv: list[str], payload: Any = None) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert payload is None
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 404")

    monkeypatch.setattr(publication, "execute", execute)
    with pytest.raises(publication.GateError, match="public base|base commit.*public"):
        publication.publish_snapshot(selected, publication.RunLog(io.StringIO()))
    assert len(calls) == 1 and "--method" not in calls[0]


def test_working_attributes_cannot_hide_text_from_the_normal_scanner(
    publication: ModuleType,
) -> None:
    class SelectedBlob:
        def run(self, *args: str) -> bytes:
            if args[0] == "ls-files":
                return b"100644 " + b"a" * 40 + b" 0\tselected.txt\x00"
            if args[0] == "check-attr":
                kind = b"unspecified" if "--cached" in args else b"unset"
                return b"selected.txt\x00diff\x00" + kind + b"\x00"
            assert args == ("cat-file", "blob", "a" * 40)
            return b"ordinary selected source\n"

        def text(self, *_args: str) -> str:
            return "25"

    with pytest.raises(publication.GateError, match="attributes"):
        publication._text_blob(SelectedBlob(), "selected.txt", 1024)
