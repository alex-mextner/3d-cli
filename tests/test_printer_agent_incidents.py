"""Only fresh printer evidence may replace a lost repair recipient."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from printer_ops.agent_incidents import IncidentJournal
from printer_ops.agent_subscriptions import BrokerReceiptError, envelope
from printer_ops.watch import Event


def packet(*, launch: bool = True) -> dict[str, Any]:
    alert = Event(
        "u1",
        "state",
        "warning",
        "Printing paused.",
        {"to": "paused"},
        key="job-1:paused",
        ts=1000,
    )
    return envelope("u1", [alert], alert.text, recipients=None, launch=launch)


def test_same_observation_reuses_its_original_incident_and_packet(
    tmp_path: Path,
) -> None:
    journal = IncidentJournal(tmp_path)
    first = journal.stage("u1", packet(), None)
    second = journal.stage("u1", packet(), None)
    assert first == second
    assert first["incident_id"]
    assert len(journal.pending("u1")) == 1


def test_lifecycle_decision_is_persisted_before_routing_and_replayed(
    tmp_path: Path,
) -> None:
    journal = IncidentJournal(tmp_path)
    original = journal.stage("u1", packet(launch=False), None)
    loss = {
        "event_id": "loss-a",
        "session_id": "observer-a",
        "observed_at": "2026-11-23T13:00:00+00:00",
    }
    planned = journal.decide_loss("u1", loss, {"state": "paused", "job": "part.gcode"})
    assert planned is not None and planned["launch"] is False
    assert planned["incident_id"] == original["incident_id"]
    assert planned["events"][0]["data"]["_agent_loss_session"] == "observer-a"
    reopened = IncidentJournal(tmp_path)
    assert reopened.decision("loss-a") == planned
    assert reopened.decide_loss("u1", loss, {"state": "printing"}) == planned


def test_unknown_fresh_status_never_authorizes_replacement(tmp_path: Path) -> None:
    journal = IncidentJournal(tmp_path)
    journal.stage("u1", packet(), None)
    loss = {"event_id": "loss-a", "observed_at": "2026-11-23T13:00:00+00:00"}
    assert journal.decide_loss("u1", loss, None) is None
    assert journal.decision("loss-a") is None
    assert len(journal.pending("u1")) == 1


def test_recovered_printer_records_closure_without_new_work(tmp_path: Path) -> None:
    journal = IncidentJournal(tmp_path)
    original = journal.stage("u1", packet(), None)
    loss = {"event_id": "loss-a", "observed_at": "2026-11-23T13:00:00+00:00"}
    decision = journal.decide_loss("u1", loss, {"state": "complete"})
    assert decision is not None and decision["events"] == []
    assert decision["close"]["phase"] == "recovered"
    assert decision["close"]["incident_id"] == original["incident_id"]
    assert decision["close"]["launch_if_vacant"] is False


def test_explicit_retirement_does_not_reactivate_the_old_incident(
    tmp_path: Path,
) -> None:
    journal = IncidentJournal(tmp_path)
    journal.stage("u1", packet(), None)
    journal.retire("u1")
    loss = {"event_id": "loss-retired", "observed_at": "2026-11-23T13:00:00+00:00"}
    decision = journal.decide_loss("u1", loss, {"state": "paused"})
    assert decision is not None and decision["events"] == []
    assert decision["reason"] == "domain_retired"


def test_different_warning_kinds_survive_until_the_print_incident_closes(
    tmp_path: Path,
) -> None:
    journal = IncidentJournal(tmp_path)
    journal.stage("u1", packet(), None)
    fault = Event(
        "u1",
        "heater_fault",
        "critical",
        "Heater needs checking.",
        {"heater": "bed"},
        key="heater",
        ts=1001,
    )
    journal.stage(
        "u1", envelope("u1", [fault], fault.text, recipients=None, launch=True), None
    )
    loss = {"event_id": "loss-all", "observed_at": "2026-11-23T13:00:00+00:00"}
    decision = journal.decide_loss("u1", loss, {"state": "paused"})
    assert decision is not None
    assert {event["kind"] for event in decision["events"]} == {"state", "heater_fault"}


def test_new_filename_does_not_reopen_an_old_print_fault(tmp_path: Path) -> None:
    journal = IncidentJournal(tmp_path)
    original = packet()
    original["observations"][0]["facts"]["filename"] = "old-job.gcode"
    journal.stage("u1", original, None)
    loss = {"event_id": "loss-old-job", "observed_at": "2026-11-23T13:00:00+00:00"}
    decision = journal.decide_loss(
        "u1", loss, {"state": "printing", "filename": "new-job.gcode"}
    )
    assert decision is not None and decision["events"] == []
    assert decision["close"]["phase"] == "recovered"


def test_admitted_history_compacts_but_replays_the_exact_original_envelope(
    tmp_path: Path,
) -> None:
    journal = IncidentJournal(tmp_path)
    original = journal.stage("u1", packet(), None)
    journal.admitted(original["event_id"], {"status": "pending"})
    assert journal.pending("u1") == []
    assert journal.stage("u1", packet(), None) == original
    with journal.db() as db:
        stored = db.execute("SELECT packet FROM outgoing").fetchone()["packet"]
    assert "observations" not in stored


def test_journal_open_failure_is_a_typed_refusal_and_preserves_existing_bytes(
    tmp_path: Path,
) -> None:
    target = tmp_path / "another-file"
    target.write_text("unrelated data")
    (tmp_path / "printer-incidents.sqlite3").symlink_to(target)
    with pytest.raises(BrokerReceiptError, match="journal is unavailable"):
        IncidentJournal(tmp_path).stage("u1", packet(), None)
    assert target.read_text() == "unrelated data"
