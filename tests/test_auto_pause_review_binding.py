"""Only a fresh, verified camera decision for the same native job can pause it."""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_printer_auto_pause import FILE, JOB, NOW, START, Clock, FakePrinter, detached, pauser

from printer_ops.auto_pause import AutoPauser, qualifying_event
from printer_ops.base import JobRecord
from printer_ops.watch import CRITICAL, Event


@pytest.fixture
def review_contract(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    contract = SimpleNamespace(qualifies=lambda event, *, now: True)
    monkeypatch.setitem(sys.modules, "printer_ops.vision_review_contract", contract)
    return contract


def review(**overrides: Any) -> Event:
    data = {
        "expected_job_id": JOB, "expected_filename": FILE, "expected_job_start": START,
        "review_request_id": "a" * 32, "review_result": "/private/review/result.json",
        "review_request": "/private/review/request.json", **overrides,
    }
    return Event("u1", "vision_review_confirmed", CRITICAL, "verified failure", data, ts=NOW - 10)


@pytest.mark.parametrize("stamp", [NOW + 1, float("inf"), float("nan"), True])
def test_future_or_invalid_event_cannot_qualify(stamp: float) -> None:
    assert qualifying_event([detached(ts=stamp)], now=NOW) is None


def test_foreign_printer_cannot_even_open_the_adapter(tmp_path: Path) -> None:
    def unexpected() -> Any:
        pytest.fail("a foreign event must not contact this printer")
    guard = AutoPauser("u1", adapter=unexpected, claim_dir=tmp_path / "claims", clock=lambda: NOW)
    assert guard.pause([replace(detached(), printer="k1")]) is None


def test_verified_review_pauses_and_keeps_durable_decision_links(
    tmp_path: Path, review_contract: SimpleNamespace,
) -> None:
    printer, clock = FakePrinter(), Clock()
    claims = tmp_path / "claims"
    event = review()
    result = pauser(printer, clock, claims).pause([event])
    assert result is not None and result.outcome == "paused" and printer.pauses == 1
    claim = json.loads((claims / f"u1-{JOB}.json").read_text())
    for key in ("review_request_id", "review_result", "review_request"):
        assert claim[key] == event.data[key]
        assert result.to_event().data[key] == event.data[key]


@pytest.mark.parametrize("overrides", [
    {"expected_job_id": "different"}, {"expected_filename": "other.gcode"},
    {"expected_job_start": START - 1}, {"expected_job_start": None},
    {"expected_job_start": float("nan")}, {"expected_job_start": True},
])
def test_review_must_match_all_native_job_identity_fields_before_claim(
    tmp_path: Path, review_contract: SimpleNamespace, overrides: dict[str, Any],
) -> None:
    printer, clock = FakePrinter(), Clock()
    claims = tmp_path / "claims"
    result = pauser(printer, clock, claims).pause([review(**overrides)])
    assert result is not None and result.outcome == "skipped"
    assert printer.pauses == 0 and not claims.exists()


def test_job_change_after_claim_never_pauses_the_replacement(
    tmp_path: Path, review_contract: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer, clock = FakePrinter(), Clock()
    original = printer.record
    changed = JobRecord(FILE, "in_progress", START + 1, 0.0, 0.0, "00006E")
    records = iter([[original], [changed]])
    monkeypatch.setattr(printer, "history", lambda _limit: next(records))
    claims = tmp_path / "claims"
    result = pauser(printer, clock, claims).pause([review()])
    assert result is not None and result.outcome == "skipped" and printer.pauses == 0
    (audit,) = (claims / "refused").glob("*.json")
    claim = json.loads(audit.read_text())
    assert claim["outcome"] == "skipped" and claim["terminal"] is True
    assert not (claims / f"u1-{JOB}.json").exists()
    assert not (claims / "u1-00006E.json").exists()


def test_durable_decision_rechecked_immediately_before_pause(
    tmp_path: Path, review_contract: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer, clock = FakePrinter(), Clock()
    claims = tmp_path / "claims"
    monkeypatch.setattr(review_contract, "qualifies", lambda event, *, now: not claims.exists())
    result = pauser(printer, clock, claims).pause([review()])
    assert result is not None and result.outcome == "skipped"
    assert printer.pauses == 0
    (audit,) = (claims / "refused").glob("*.json")
    claim = json.loads(audit.read_text())
    assert claim["terminal"] is True and claim["pause_acknowledged"] is False
    assert not (claims / f"u1-{JOB}.json").exists()


def test_failed_contract_cannot_contact_hardware(
    tmp_path: Path, review_contract: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(review_contract, "qualifies", lambda event, *, now: False)
    guard = AutoPauser("u1", adapter=lambda: pytest.fail("unverified decision"),
                       claim_dir=tmp_path / "claims", clock=lambda: NOW)
    result = guard.pause([review()])
    assert result is not None and result.outcome == "skipped"
    assert result.action_status == "known_unsent"
    assert result.to_event().data["review_request_id"] == "a" * 32


def test_unsent_refusal_releases_only_its_claim_so_fresh_event_can_pause(
    tmp_path: Path, review_contract: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer, clock = FakePrinter(), Clock()
    claims = tmp_path / "claims"
    claim_path = claims / f"u1-{JOB}.json"
    guard = pauser(printer, clock, claims)
    monkeypatch.setattr(review_contract, "qualifies", lambda event, *, now: not claim_path.exists())
    refused = guard.pause([review()])
    assert refused is not None and refused.outcome == "skipped" and printer.pauses == 0
    assert not claim_path.exists()
    audits = list((claims / "refused").glob("*.json"))
    assert len(audits) == 1
    audit = json.loads(audits[0].read_text())
    assert audit["terminal"] is True and audit["pause_attempted"] is False
    assert audit["review_request_id"] == "a" * 32
    monkeypatch.setattr(review_contract, "qualifies", lambda event, *, now: True)
    accepted = guard.pause([review()])
    assert accepted is not None and accepted.outcome == "paused" and printer.pauses == 1
    printer.state = "printing"
    duplicate = guard.pause([review()])
    assert duplicate is not None and duplicate.outcome == "skipped" and printer.pauses == 1


def test_native_attempt_failure_keeps_the_claim_and_blocks_retry(
    tmp_path: Path, review_contract: SimpleNamespace,
) -> None:
    printer, clock = FakePrinter(), Clock()
    printer.pause_error = RuntimeError("unknown native outcome")
    printer.pause_takes_effect = False
    claims = tmp_path / "claims"
    guard = pauser(printer, clock, claims, verify_s=0)
    failed = guard.pause([review()])
    assert failed is not None and failed.outcome == "failed" and printer.pauses == 1
    assert failed.action_status == "actual_or_unknown"
    assert (claims / f"u1-{JOB}.json").is_file()
    duplicate = guard.pause([review()])
    assert duplicate is not None and duplicate.outcome == "skipped" and printer.pauses == 1
    assert duplicate.action_status == "previous_claim"


def test_unsent_cleanup_never_removes_a_replacement_claim(
    tmp_path: Path, review_contract: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer, clock = FakePrinter(), Clock()
    claims = tmp_path / "claims"
    claim_path = claims / f"u1-{JOB}.json"
    def decision(event: Event, *, now: float) -> bool:
        if claim_path.exists():
            claim_path.unlink()
            claim_path.write_text("someone else owns this claim")
            return False
        return True
    monkeypatch.setattr(review_contract, "qualifies", decision)
    result = pauser(printer, clock, claims).pause([review()])
    assert result is not None and result.outcome == "skipped" and printer.pauses == 0
    assert claim_path.read_text() == "someone else owns this claim"


def test_unsent_claim_stays_when_refusal_audit_cannot_be_persisted(
    tmp_path: Path, review_contract: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from printer_ops import auto_pause

    printer, clock = FakePrinter(), Clock()
    claims = tmp_path / "claims"
    claim_path = claims / f"u1-{JOB}.json"
    monkeypatch.setattr(review_contract, "qualifies", lambda event, *, now: not claim_path.exists())
    def fail_audit(*args: Any) -> None:
        raise OSError("audit disk unavailable")
    monkeypatch.setattr(auto_pause, "_write_result", fail_audit)
    result = pauser(printer, clock, claims).pause([review()])
    assert result is not None and "release unverified" in result.detail
    assert printer.pauses == 0 and claim_path.is_file()


def test_review_uses_exact_native_identity_without_comparing_host_and_printer_clocks(
    tmp_path: Path, review_contract: SimpleNamespace,
) -> None:
    printer, clock = FakePrinter(), Clock()
    native_start = NOW + 10000.0
    printer.record = JobRecord(FILE, "in_progress", native_start, 0.0, 0.0, JOB)
    event = review(expected_job_start=native_start)
    result = pauser(printer, clock, tmp_path / "claims").pause([event])
    assert result is not None and result.outcome == "paused" and printer.pauses == 1


def test_review_expired_before_selection_gets_explicit_unsent_receipt(
    tmp_path: Path, review_contract: SimpleNamespace,
) -> None:
    guard = AutoPauser("u1", adapter=lambda: pytest.fail("expired review contacted hardware"),
                       claim_dir=tmp_path / "claims", clock=lambda: NOW)
    result = guard.pause([replace(review(), ts=NOW - 601)])
    assert result is not None and result.outcome == "skipped"
    assert result.action_status == "known_unsent"
    assert result.to_event().data["review_request_id"] == "a" * 32
