"""Printer facts and policy over the shared agent-sub transport.

This module keeps a producer outbox until the shared broker proves durable
admission. It owns no subscriber registry, process launch, retry budget or
endpoint-generation receipt.
"""

from __future__ import annotations

import datetime
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from errors import ThreeDError
from printer_ops.watch import Event

Runner = Callable[..., subprocess.CompletedProcess[str]]
_REAL_RUN = subprocess.run
DIGEST = re.compile(r"[a-f0-9]{64}")
SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
MAX_ENVELOPE_BYTES = (
    30_000  # leave room for domain incident IDs under the shared 32 KiB limit
)
SAFE_FACTS = frozenset(
    {
        "from",
        "to",
        "state",
        "code",
        "progress",
        "filename",
        "heater",
        "target",
        "actual",
        "confidence",
        "probability",
        "reason",
        "policy",
        "paused",
        "job",
    }
)


class BrokerReceiptError(ThreeDError):
    """The producer retains its event because admission is not proved."""

    def __init__(
        self, reason: str, *, uncertain: bool = True, retained: bool = False
    ) -> None:
        super().__init__(
            reason,
            command="printer",
            remediation=[
                "Inspect the shared agent-sub source status before retrying or starting another worker."
            ],
        )
        self.uncertain = uncertain
        self.retained = retained


def canonical(value: Any) -> str:
    """Canonical producer JSON, with non-finite observations refused."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def source_for(printer: str) -> str:
    """Keep ordinary printer IDs readable without colliding on longer names."""
    value = "3d-printer-" + printer
    if SOURCE.fullmatch(value):
        return value
    slug = re.sub(r"[^A-Za-z0-9_.-]", "-", printer)[:35]
    return (
        "3d-printer-" + slug + "-" + hashlib.sha256(printer.encode()).hexdigest()[:12]
    )


def write_private(path: Path, value: Any, *, immutable: bool = False) -> None:
    """Publish complete private JSON under a process-safe lock and fsync it."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    encoded = canonical(value) + "\n"
    lock = os.open(
        path.parent / ".publish.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if immutable and path.exists():
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                if stream.read() != encoded:
                    raise BrokerReceiptError(
                        "An immutable printer event conflicts with its outbox.",
                        uncertain=False,
                    )
            return
        _replace_private(path, encoded)
    finally:
        os.close(lock)


def _replace_private(path: Path, encoded: str) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def state_root() -> Path:
    """Producer files belong to the existing printer state scope."""
    base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    return base / "3d-cli" / "agent-subscriptions"


def prepare_profile(printer: str) -> None:
    """Defer printer-role imports until an actual broker operation needs them."""
    from printer_ops.printer_agent import ensure_shared_profile

    ensure_shared_profile(printer)


def bounded_text(value: str, limit: int) -> str:
    """Bound UTF-8 evidence without splitting a code point or hiding truncation."""
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return encoded.decode("utf-8")
    return encoded[: limit - 3].decode("utf-8", errors="ignore") + "…"


def _observation(event: Event) -> dict[str, Any]:
    from printer_ops.subscriptions import frames_of

    facts = {
        key: value
        for key, value in event.data.items()
        if key in SAFE_FACTS and isinstance(value, (str, int, float, bool, type(None)))
    }
    paths = list(dict.fromkeys(frames_of(event)))
    frames = [path for path in paths if len(path.encode("utf-8")) <= 1024][:8]
    original = {
        "message": event.text,
        "key": event.key,
        "kind": event.kind,
        "facts": facts,
        "frames": paths,
    }
    return {
        "kind": bounded_text(event.kind, 128),
        "severity": event.severity,
        "key": bounded_text(event.key, 512),
        "message": bounded_text(event.text, 2048),
        "facts": {
            key: bounded_text(value, 512) if isinstance(value, str) else value
            for key, value in facts.items()
        },
        "frames": frames,
        "omitted_frames": len(paths) - len(frames),
        "evidence_sha256": hashlib.sha256(canonical(original).encode()).hexdigest(),
        "observed_at": datetime.datetime.fromtimestamp(
            event.ts, datetime.timezone.utc
        ).isoformat(timespec="microseconds"),
    }


def envelope(
    printer: str,
    events: Sequence[Event],
    message: str,
    *,
    recipients: Sequence[str] | None,
    launch: bool,
    phase: str = "opened",
    purpose: str = "repair",
) -> dict[str, Any]:
    """Derive a replay-stable event from the original printer observations."""
    if not events or any(event.printer != printer for event in events):
        raise BrokerReceiptError(
            "A broker event needs observations from exactly one printer.",
            uncertain=False,
        )
    if recipients is not None and len(set(recipients)) > 64:
        raise BrokerReceiptError(
            "An explicit delivery permits at most 64 sessions.", uncertain=False
        )
    observations = sorted((_observation(event) for event in events), key=canonical)
    mode = "observers" if recipients is not None else purpose
    payload: dict[str, Any] = {
        "source": source_for(printer),
        "phase": phase,
        "kind": "printer-" + purpose,
        "printer": bounded_text(printer, 512),
        "observed_at": max(item["observed_at"] for item in observations),
        "launch_if_vacant": launch if recipients is None else False,
        "message": bounded_text(message, 4096),
        "observations": observations,
        "observation_count": len(observations),
        "observations_sha256": hashlib.sha256(
            canonical(observations).encode()
        ).hexdigest(),
    }
    _bound_observations(payload)
    identity = {
        "envelope": payload,
        "recipients": sorted(set(recipients)) if recipients is not None else None,
    }
    payload["event_id"] = (
        "3d:" + mode + ":" + hashlib.sha256(canonical(identity).encode()).hexdigest()
    )
    return payload


def _bound_observations(payload: dict[str, Any]) -> None:
    """Keep recent severe evidence and explicitly describe any bounded overflow."""
    observations = sorted(
        payload["observations"],
        key=lambda row: (
            {"critical": 0, "warning": 1}.get(row["severity"], 2),
            -datetime.datetime.fromisoformat(row["observed_at"]).timestamp(),
            canonical(row),
        ),
    )
    payload["observations"] = observations[:128]
    payload["evidence_note"] = (
        "Evidence text and frame lists are bounded. Inspect current printer state and original frame files before acting."
    )
    payload["omitted_observations"] = len(observations) - len(payload["observations"])
    while len(canonical(payload).encode()) > MAX_ENVELOPE_BYTES:
        if len(payload["observations"]) <= 1:
            raise BrokerReceiptError(
                "One printer observation exceeds the shared evidence limit.",
                uncertain=False,
            )
        payload["observations"].pop()
        payload["omitted_observations"] += 1


@dataclass(frozen=True)
class Receipt:
    """A shared broker admission is distinct from endpoint acceptance."""

    status: str
    durable: bool
    source: str
    event_id: str
    digest: str
    data: dict[str, Any]

    @property
    def delivered(self) -> bool:
        return self.status == "delivered"

    @property
    def owned(self) -> bool:
        """Whether the shared broker retains responsibility for this delivery."""
        return self.durable and self.status not in {"recorded", "missing", "error"}


class SelectedDelivery(Protocol):
    """Only the shared selected-recipient delivery surface used by domain routing."""

    def deliver(
        self,
        printer: str,
        events: list[Event],
        message: str,
        *,
        recipients: Sequence[str],
        purpose: str = "observer",
    ) -> Receipt: ...


class DeliveryBroker(SelectedDelivery, Protocol):
    """Delivery plus durable receipt observation, without worker ownership methods."""

    def status(self, printer: str, event_id: str | None = None) -> dict[str, Any]: ...


class AgentSubscriptions:
    """Thin printer caller of the installed shared CLI; effects are injectable."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        runner: Runner = subprocess.run,
        command: str = "agent-sub",
        prepare: Callable[[str], None] = prepare_profile,
    ) -> None:
        self.root = root or state_root()
        self.runner = runner
        self.command = command
        self.prepare = prepare

    def guard(self) -> None:
        """An uninjected test must never contact the real broker or create profiles."""
        from printer_ops.printer_agent import spawn_refusal

        if self.runner is _REAL_RUN and (reason := spawn_refusal()):
            raise BrokerReceiptError(
                f"The real shared broker is refused under a test ({reason}).",
                uncertain=False,
            )

    def _request(self, command: str, printer: str, *args: str) -> dict[str, Any]:
        self.guard()
        argv = [self.command, command, "--source", source_for(printer), *args]
        try:
            result = self.runner(argv, text=True, capture_output=True, timeout=35.0)
        except FileNotFoundError as exc:
            raise BrokerReceiptError(
                "The installed agent-sub dependency is unavailable.", uncertain=False
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise BrokerReceiptError(
                "The shared broker outcome could not be confirmed."
            ) from exc
        if result.returncode != 0:
            raise BrokerReceiptError(
                "The shared broker refused or could not confirm this operation."
            )
        try:
            reply = json.loads(result.stdout)
        except (TypeError, ValueError) as exc:
            raise BrokerReceiptError(
                "The shared broker returned no valid receipt."
            ) from exc
        if (
            not isinstance(reply, dict)
            or type(reply.get("protocol_version")) is not int
            or reply["protocol_version"] != 1
        ):
            raise BrokerReceiptError(
                "The shared broker returned an invalid receipt shape."
            )
        return reply

    @staticmethod
    def _receipt(reply: dict[str, Any], packet: dict[str, Any]) -> Receipt:
        if (
            type(reply.get("protocol_version")) is not int
            or reply["protocol_version"] != 1
            or reply.get("durable") is not True
            or reply.get("source") != packet["source"]
            or reply.get("event_id") != packet["event_id"]
            or not isinstance(reply.get("digest"), str)
            or not DIGEST.fullmatch(reply["digest"])
        ):
            raise BrokerReceiptError(
                "No matching durable admission receipt was returned."
            )
        if reply.get("status") not in {"pending", "launched", "delivered", "recorded"}:
            raise BrokerReceiptError("The durable receipt has no status.")
        return Receipt(
            reply["status"],
            True,
            reply["source"],
            reply["event_id"],
            reply["digest"],
            reply,
        )

    def _persist(self, packet: dict[str, Any]) -> Path:
        path = (
            self.root
            / "outbox"
            / packet["source"]
            / (hashlib.sha256(packet["event_id"].encode()).hexdigest() + ".json")
        )
        try:
            write_private(path, packet, immutable=True)
        except OSError as exc:
            raise BrokerReceiptError(
                "The printer event could not be persisted.", uncertain=False
            ) from exc
        return path

    def _submit(
        self, printer: str, packet: dict[str, Any], recipients: Sequence[str] | None
    ) -> Receipt:
        self.guard()
        try:
            self.prepare(printer)
        except (ThreeDError, OSError) as exc:
            raise BrokerReceiptError(
                "The trusted shared printer profile could not be prepared.",
                uncertain=False,
            ) from exc
        path = self._persist(packet)
        args = ["--event-file", str(path)]
        command = "publish" if recipients is None else "deliver"
        for recipient in sorted(set(recipients or [])):
            args.extend(["--recipient", recipient])
        try:
            reply = self._request(command, printer, *args)
        except BrokerReceiptError as original:
            # A lost CLI response is not permission for a second worker. The same
            # immutable event may already be durable in the shared spool.
            if not original.uncertain:
                raise
            try:
                reply = self._request(
                    "status", printer, "--event-id", packet["event_id"]
                )
            except BrokerReceiptError:
                raise original from None
        receipt = self._receipt(reply, packet)
        # The shared spool now owns the immutable payload. The domain journal
        # retains any unadmitted work and its digest; completed payload copies
        # must not accumulate forever in the producer outbox.
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        return receipt

    def publish(
        self,
        printer: str,
        events: Sequence[Event],
        message: str,
        *,
        launch: bool = True,
        phase: str = "opened",
        purpose: str = "repair",
    ) -> Receipt:
        packet = envelope(
            printer,
            events,
            message,
            recipients=None,
            launch=launch,
            phase=phase,
            purpose=purpose,
        )
        return self._submit(printer, packet, None)

    def deliver(
        self,
        printer: str,
        events: Sequence[Event],
        message: str,
        *,
        recipients: Sequence[str],
        purpose: str = "observer",
    ) -> Receipt:
        packet = envelope(
            printer,
            events,
            message,
            recipients=recipients,
            launch=False,
            purpose=purpose,
        )
        return self._submit(printer, packet, recipients)

    def status(self, printer: str, event_id: str | None = None) -> dict[str, Any]:
        args = ["--event-id", event_id] if event_id is not None else []
        return self._request("status", printer, *args)

    def retire(self, printer: str) -> dict[str, Any]:
        return self._request("retire", printer)
