"""An index persistence failure cannot contaminate a later successful replay segment."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from errors import InvalidArgument
from printer_ops import vision_evidence as evidence


def fail_next_index_fsync(monkeypatch: pytest.MonkeyPatch) -> None:
    original = os.fsync
    failed = False
    def fsync(descriptor: int) -> None:
        nonlocal failed
        target = Path(f"/proc/self/fd/{descriptor}").readlink()
        if target.name == "meta.jsonl" and not failed:
            failed = True
            raise OSError("index fsync failed after the row was written")
        original(descriptor)
    monkeypatch.setattr(evidence.os, "fsync", fsync)


def test_post_write_index_failure_rotates_to_new_replayable_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = evidence.EvidenceArchive(tmp_path, "k1", 1000.0)
    broken, old_id = archive.directory, archive.job_id
    fail_next_index_fsync(monkeypatch)
    with pytest.raises(OSError, match="index fsync"):
        archive.save(b"lost capture", b"overlay", {"captured_at": 1001.0})
    assert (broken / "meta.jsonl").read_text().strip()
    path = archive.save(b"fresh capture", b"overlay", {"captured_at": 1002.0})
    assert path.parent != broken and archive.job_id != old_id
    rows = [json.loads(line) for line in (path.parent / "meta.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["captured_at"] == 1002.0
    gap = rows[0]["previous_incomplete_segment"]
    assert gap["observed_job_id"] == old_id and gap["directory"] == broken.name
    assert gap["lost_capture"] == {"captured_at": 1001.0,
                                    "raw_sha256": hashlib.sha256(b"lost capture").hexdigest(),
                                    "restored": False}
    assert rows[0]["sequence_complete"] is False
    assert evidence.replay_paths(path.parent) == [path.with_suffix(".raw.jpg")]
    with pytest.raises(InvalidArgument, match="incomplete"):
        evidence.replay_paths(broken)


def test_recovered_segment_does_not_return_a_duplicate_from_failed_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = evidence.EvidenceArchive(tmp_path, "k1", 1000.0)
    first = archive.save(b"same pixels", b"overlay", {"captured_at": 1000.0})
    fail_next_index_fsync(monkeypatch)
    with pytest.raises(OSError):
        archive.save(b"lost", b"overlay", {"captured_at": 1001.0})
    recovered = archive.save(b"same pixels", b"overlay", {"captured_at": 1002.0})
    assert recovered.parent != first.parent
    assert first.with_suffix(".raw.jpg").read_bytes() == b"same pixels"
    row = json.loads(recovered.with_suffix(".json").read_text())
    assert row["captured_at"] == 1002.0 and row["observation_count"] == 1
    assert evidence.replay_paths(recovered.parent) == [recovered.with_suffix(".raw.jpg")]
