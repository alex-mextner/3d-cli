"""Durable printer decisions, never a subscriber or process registry.

The shared broker owns delivery and liveness. This journal retains printer
observations, pre-admission envelopes and decisions made after its loss events.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from printer_ops.agent_subscriptions import (
    BrokerReceiptError,
    canonical,
    source_for,
    state_root,
)

ACTIVE_STATES = frozenset({"printing", "paused", "error"})
CLOSED_STATES = frozenset(
    {"idle", "complete", "completed", "cancelled", "canceled", "ready", "standby"}
)
INCIDENT_KINDS = frozenset({"printer-repair", "printer-observer", "printer-steer"})


def identity(*values: Any) -> str:
    return hashlib.sha256(canonical(values).encode()).hexdigest()


def _stamp(value: str) -> float:
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class IncidentJournal:
    """Atomic local domain intent survives a lost CLI reply or watcher restart."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or state_root()
        self.path = self.root / "printer-incidents.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            connection = sqlite3.connect(self.path, timeout=5)
            connection.row_factory = sqlite3.Row
            return connection
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise BrokerReceiptError(
                "The printer incident journal is unavailable.", uncertain=False
            ) from exc

    @contextlib.contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS outgoing (
                    event_id TEXT PRIMARY KEY, printer TEXT NOT NULL,
                    packet TEXT NOT NULL, recipients TEXT,
                    admitted INTEGER NOT NULL DEFAULT 0, receipt TEXT);
                CREATE TABLE IF NOT EXISTS current_incident (
                    printer TEXT PRIMARY KEY, incident_id TEXT NOT NULL,
                    packet TEXT NOT NULL, active INTEGER NOT NULL, launch INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS decisions (
                    event_id TEXT PRIMARY KEY, printer TEXT NOT NULL,
                    decision TEXT NOT NULL, routed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS domain_intents (
                    identity TEXT PRIMARY KEY, printer TEXT NOT NULL, kind TEXT NOT NULL,
                    payload TEXT NOT NULL, complete INTEGER NOT NULL DEFAULT 0);
            """)
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except (sqlite3.Error, OSError, ValueError) as exc:
            with contextlib.suppress(sqlite3.Error):
                connection.rollback()
            raise BrokerReceiptError(
                "The printer incident journal is unavailable.", uncertain=False
            ) from exc
        finally:
            connection.close()

    @staticmethod
    def _active_packet(packet: dict[str, Any]) -> bool:
        return packet.get("kind") in INCIDENT_KINDS and any(
            observation.get("severity") in {"warning", "critical"}
            for observation in packet.get("observations", [])
        )

    def _bind_incident(
        self, db: sqlite3.Connection, printer: str, packet: dict[str, Any]
    ) -> None:
        if not self._active_packet(packet):
            return
        current = db.execute(
            "SELECT * FROM current_incident WHERE printer=?", (printer,)
        ).fetchone()
        incident = (
            current["incident_id"]
            if current and current["active"]
            else "printer-" + identity(printer, packet["event_id"])
        )
        packet["incident_id"] = incident
        launch = (
            packet.get("domain_fallback_allowed", packet.get("launch_if_vacant", False))
            is True
        )
        retained = dict(packet)
        if current and current["active"]:
            previous = json.loads(current["packet"])
            retained["observations"] = self._merge_observations(previous, packet)
        db.execute(
            "INSERT INTO current_incident VALUES(?,?,?,?,?) ON CONFLICT(printer) DO UPDATE SET "
            "incident_id=excluded.incident_id,packet=excluded.packet,active=1,launch=excluded.launch",
            (printer, incident, canonical(retained), 1, int(launch)),
        )

    @staticmethod
    def _merge_observations(
        previous: dict[str, Any], current: dict[str, Any]
    ) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for observation in previous.get("observations", []) + current.get(
            "observations", []
        ):
            facts = observation.get("facts") or {}
            key = identity(
                observation.get("kind"), facts.get("heater"), facts.get("code")
            )
            before = latest.get(key)
            if before is None or observation["observed_at"] >= before["observed_at"]:
                latest[key] = observation
        return sorted(latest.values(), key=lambda row: row["observed_at"])[-128:]

    def stage(
        self, printer: str, packet: dict[str, Any], recipients: Sequence[str] | None
    ) -> dict[str, Any]:
        """Return the original immutable envelope, bound to its original incident."""
        selected = (
            canonical(sorted(set(recipients))) if recipients is not None else None
        )
        with self.db() as db:
            row = db.execute(
                "SELECT packet,recipients FROM outgoing WHERE event_id=?",
                (packet["event_id"],),
            ).fetchone()
            if row:
                return self._replay(row, packet, selected)
            value = dict(packet)
            self._bind_incident(db, printer, value)
            db.execute(
                "INSERT INTO outgoing(event_id,printer,packet,recipients) VALUES(?,?,?,?)",
                (value["event_id"], printer, canonical(value), selected),
            )
            return value

    @staticmethod
    def _replay(
        row: sqlite3.Row, packet: dict[str, Any], selected: str | None
    ) -> dict[str, Any]:
        original = json.loads(row["packet"])
        incoming = {key: value for key, value in packet.items() if key != "incident_id"}
        expected = original.get("admitted_digest")
        if expected is None:
            comparable = {
                key: value for key, value in original.items() if key != "incident_id"
            }
            expected = identity(comparable)
        if expected != identity(incoming) or row["recipients"] != selected:
            raise BrokerReceiptError(
                "A printer routing intent conflicts with its original event.",
                uncertain=False,
            )
        if original.get("incident_id"):
            incoming["incident_id"] = original["incident_id"]
        return incoming

    def admitted(self, event_id: str, receipt: dict[str, Any]) -> None:
        with self.db() as db:
            row = db.execute(
                "SELECT packet FROM outgoing WHERE event_id=?", (event_id,)
            ).fetchone()
            if row is None:
                raise BrokerReceiptError(
                    "The printer admission has no original producer intent."
                )
            packet = json.loads(row["packet"])
            if "admitted_digest" not in packet:
                comparable = {
                    key: value for key, value in packet.items() if key != "incident_id"
                }
                packet = {
                    "admitted_digest": identity(comparable),
                    "incident_id": packet.get("incident_id"),
                }
            db.execute(
                "UPDATE outgoing SET admitted=1,packet=?,receipt=? WHERE event_id=?",
                (canonical(packet), canonical(receipt), event_id),
            )

    def intent(
        self, key: str, printer: str, kind: str, create: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        """Persist a domain action's original facts before its first delivery."""
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM domain_intents WHERE identity=?", (key,)
            ).fetchone()
            if row:
                if row["printer"] != printer or row["kind"] != kind:
                    raise BrokerReceiptError(
                        "A printer action identity conflicts with its original intent."
                    )
                payload = json.loads(row["payload"])
                if "completed_payload_sha256" not in payload:
                    return payload
                original = create()
                if identity(original) != payload["completed_payload_sha256"]:
                    raise BrokerReceiptError(
                        "A completed printer action conflicts with its original facts."
                    )
                return original
            payload = create()
            db.execute(
                "INSERT INTO domain_intents(identity,printer,kind,payload) VALUES(?,?,?,?)",
                (key, printer, kind, canonical(payload)),
            )
            return payload

    def intents(self, printer: str, kind: str) -> list[tuple[str, dict[str, Any]]]:
        with self.db() as db:
            rows = db.execute(
                "SELECT identity,payload FROM domain_intents WHERE printer=? AND kind=? AND complete=0",
                (printer, kind),
            ).fetchall()
        return [(row["identity"], json.loads(row["payload"])) for row in rows]

    def get_intent(self, key: str) -> dict[str, Any] | None:
        with self.db() as db:
            row = db.execute(
                "SELECT payload FROM domain_intents WHERE identity=?", (key,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def complete_intent(self, key: str, *, compact: bool = False) -> None:
        with self.db() as db:
            row = db.execute(
                "SELECT payload FROM domain_intents WHERE identity=?", (key,)
            ).fetchone()
            if not row:
                return
            payload = json.loads(row["payload"])
            if compact and "completed_payload_sha256" not in payload:
                payload = {"completed_payload_sha256": identity(payload)}
            db.execute(
                "UPDATE domain_intents SET complete=1,payload=? WHERE identity=?",
                (canonical(payload), key),
            )

    def completed_intent(self, key: str) -> bool:
        with self.db() as db:
            row = db.execute(
                "SELECT complete FROM domain_intents WHERE identity=?", (key,)
            ).fetchone()
        return bool(row and row["complete"])

    def pending(self, printer: str) -> list[dict[str, Any]]:
        with self.db() as db:
            rows = db.execute(
                "SELECT packet,recipients FROM outgoing WHERE printer=? AND admitted=0",
                (printer,),
            ).fetchall()
        items = [
            {
                "packet": json.loads(row["packet"]),
                "recipients": json.loads(row["recipients"])
                if row["recipients"] is not None
                else None,
            }
            for row in rows
        ]
        return sorted(
            items,
            key=lambda item: (
                item["packet"]["phase"] != "recovered",
                item["packet"]["observed_at"],
            ),
        )

    def active(self, printer: str) -> dict[str, Any] | None:
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM current_incident WHERE printer=? AND active=1",
                (printer,),
            ).fetchone()
        return dict(row) if row else None

    def retire(self, printer: str) -> None:
        """Explicit stop/handoff closes old intent; a later warning opens new work."""
        with self.db() as db:
            db.execute(
                "UPDATE current_incident SET active=0 WHERE printer=?", (printer,)
            )

    def decision(self, event_id: str) -> dict[str, Any] | None:
        with self.db() as db:
            row = db.execute(
                "SELECT decision FROM decisions WHERE event_id=?", (event_id,)
            ).fetchone()
        return json.loads(row["decision"]) if row else None

    def _closure(
        self, printer: str, current: sqlite3.Row, loss: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "source": source_for(printer),
            "event_id": "3d:recovered:"
            + identity(loss["event_id"], current["incident_id"]),
            "incident_id": current["incident_id"],
            "phase": "recovered",
            "kind": "printer-recovery",
            "observed_at": loss["observed_at"],
            "launch_if_vacant": False,
            "reason": "Fresh printer state proves the previous print incident ended.",
        }

    @staticmethod
    def _revisions(
        current: sqlite3.Row, loss: dict[str, Any], snapshot: dict[str, Any]
    ) -> list[dict[str, Any]]:
        packet = json.loads(current["packet"])
        observations = packet.get("observations", [])
        events = []
        for observation in observations:
            if observation.get("severity") not in {"warning", "critical"}:
                continue
            data = dict(observation.get("facts") or {})
            data.update(
                _agent_revision=loss["event_id"],
                _agent_loss_session=loss.get("session_id"),
                _agent_launch_if_vacant=bool(current["launch"]),
                fresh_state=snapshot["state"],
            )
            data["frames"] = observation.get("frames", [])
            events.append(
                {
                    "printer": current["printer"],
                    "kind": observation["kind"],
                    "severity": observation["severity"],
                    "text": observation["message"]
                    + " Previous recipient was lost; judge fresh evidence before acting.",
                    "data": data,
                    "key": observation["key"]
                    + ":loss:"
                    + identity(loss["event_id"])[:16],
                    "ts": _stamp(loss["observed_at"]),
                }
            )
        return events

    def _decide(
        self,
        printer: str,
        current: sqlite3.Row | None,
        loss: dict[str, Any],
        snapshot: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        base = {
            "event_id": loss["event_id"],
            "printer": printer,
            "events": [],
            "close": None,
            "incident_id": current["incident_id"] if current else None,
            "launch": False,
        }
        if not current or not current["active"]:
            return {**base, "reason": "domain_retired"}
        state = str(snapshot.get("state", "")).lower() if snapshot else ""
        if state in CLOSED_STATES or self._different_job(current, snapshot):
            return {
                **base,
                "reason": "recovered",
                "close": self._closure(printer, current, loss),
            }
        if state not in ACTIVE_STATES or snapshot is None:
            return None
        return {
            **base,
            "reason": "fresh_open_incident",
            "launch": bool(current["launch"]),
            "events": self._revisions(current, loss, snapshot),
        }

    @staticmethod
    def _different_job(current: sqlite3.Row, snapshot: dict[str, Any] | None) -> bool:
        filename = snapshot.get("filename") if snapshot else None
        if not filename:
            return False
        prior = json.loads(current["packet"])
        filenames = {
            row.get("facts", {}).get("filename")
            for row in prior.get("observations", [])
        }
        filenames.discard(None)
        filenames.discard("")
        return bool(filenames and filename not in filenames)

    def decide_loss(
        self, printer: str, loss: dict[str, Any], snapshot: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Persist fresh domain evidence before replaying or acknowledging a loss."""
        with self.db() as db:
            prior = db.execute(
                "SELECT decision FROM decisions WHERE event_id=?", (loss["event_id"],)
            ).fetchone()
            if prior:
                return json.loads(prior["decision"])
            current = db.execute(
                "SELECT * FROM current_incident WHERE printer=?", (printer,)
            ).fetchone()
            decision = self._decide(printer, current, loss, snapshot)
            if decision is None:
                return None
            db.execute(
                "INSERT INTO decisions(event_id,printer,decision) VALUES(?,?,?)",
                (loss["event_id"], printer, canonical(decision)),
            )
            if decision["close"]:
                db.execute(
                    "UPDATE current_incident SET active=0 WHERE printer=?", (printer,)
                )
            return decision

    def routed(self, event_id: str) -> bool:
        with self.db() as db:
            row = db.execute(
                "SELECT routed FROM decisions WHERE event_id=?", (event_id,)
            ).fetchone()
        return bool(row and row["routed"])

    def mark_routed(self, event_id: str) -> None:
        with self.db() as db:
            db.execute("UPDATE decisions SET routed=1 WHERE event_id=?", (event_id,))
