"""Explicit shared CLI receipts for printer-domain tests; no native effects."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any


class SharedCLI:
    """Record exact CLI envelopes and return only the configured service result."""

    def __init__(
        self, *, status: str = "delivered", reason: str = "", durable: bool = True
    ) -> None:
        self.status, self.reason, self.durable = status, reason, durable
        self.calls: list[list[str]] = []
        self.events: list[dict[str, Any]] = []
        self.replies: dict[str, dict[str, Any]] = {}
        self.fail = False

    def __call__(
        self, argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if self.fail:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 35))
        source = argv[argv.index("--source") + 1]
        reply: dict[str, Any] = {
            "protocol_version": 1,
            "source": source,
            "status": "missing",
            "durable": False,
            "owned": {"state": "absent", "owned": False},
        }
        if "--event-file" in argv:
            packet = json.loads(Path(argv[argv.index("--event-file") + 1]).read_text())
            self.events.append(packet)
            reply.update(
                status=self.status,
                durable=self.durable,
                event_id=packet["event_id"],
                digest="a" * 64,
                reason=self.reason,
                received_at="2026-11-23T12:00:00+00:00",
            )
            self.replies[packet["event_id"]] = reply
        elif "--event-id" in argv:
            event_id = argv[argv.index("--event-id") + 1]
            reply = self.replies.get(event_id, {**reply, "event_id": event_id})
        return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")
