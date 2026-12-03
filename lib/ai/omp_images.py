"""Strict native OMP image receipts for auditable image decisions."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ai.backends import OmpBackend

MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TRACE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class ImageCompletion:
    text: str
    model: str | None
    image_sha256: tuple[str, ...]
    returncode: int
    terminal: bool
    usable: bool
    error: str | None
    usage: dict[str, Any]
    native_stdout: str
    native_stderr: str = ""

    def receipt(self) -> dict[str, Any]:
        """A compact receipt; full native events are saved privately beside it."""
        return {key: value for key, value in asdict(self).items() if key not in {"native_stdout", "native_stderr"}}


def _rows(stdout: str) -> list[dict[str, Any]]:
    rows = []
    if len(stdout.encode()) > MAX_TRACE_BYTES:
        return rows
    for line in stdout.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _messages(rows: list[dict[str, Any]], role: str) -> list[dict[str, Any]]:
    return [row["message"] for row in rows if row.get("type") == "message_end"
            and isinstance(row.get("message"), dict) and row["message"].get("role") == role]


def _images(messages: list[dict[str, Any]]) -> tuple[str, ...]:
    hashes = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "image":
                continue
            try:
                data = base64.b64decode(item["data"], validate=True)
            except (KeyError, ValueError, TypeError):
                return ()
            hashes.append(hashlib.sha256(data).hexdigest())
    return tuple(hashes)


def _tool_used(rows: list[dict[str, Any]], messages: list[dict[str, Any]]) -> bool:
    if any(str(row.get("type", "")).startswith("tool_execution") for row in rows):
        return True
    for message in messages:
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") == "toolCall" for part in content
        ):
            return True
    return False


def _native_error(rows: list[dict[str, Any]], assistants: list[dict[str, Any]],
                  returncode: int, terminal: bool) -> str | None:
    checks = [
        (isinstance(returncode, bool) or not isinstance(returncode, int) or returncode != 0, f"native exit {returncode}"),
        (any(row.get("type") in {"error", "fatal_error"} or row.get("error") for row in rows), "native error event"),
        (not terminal, "native terminal response missing"),
        (_tool_used(rows, assistants), "unexpected tool call in a no-tools image review"),
        (not assistants or any(m.get("stopReason") != "stop" for m in assistants), "incomplete assistant response"),
    ]
    return next((reason for failed, reason in checks if failed), None)


def inspect_receipt(stdout: str, returncode: int, expected: tuple[str, ...], model: str) -> ImageCompletion:
    """Require native completion and exact bytes in native user image blocks."""
    rows = _rows(stdout)
    assistants = _messages(rows, "assistant")
    last = assistants[-1] if assistants else {}
    terminal = bool(rows) and rows[-1].get("type") == "agent_end" and rows[-1].get("isTerminal") is True
    hashes = _images(_messages(rows, "user"))
    actual = f"{last.get('provider')}/{last.get('model')}" if last.get("provider") and last.get("model") else None
    text = "".join(str(part.get("text", "")) for part in last.get("content", [])
                   if isinstance(part, dict) and part.get("type") == "text")
    checks = [
        (not expected or hashes != expected, "native images do not match the attached bytes"),
        (actual != model, "native model differs from the configured model"),
        (not text.strip(), "empty assistant answer"),
    ]
    error = _native_error(rows, assistants, returncode, terminal) or next((reason for failed, reason in checks if failed), None)
    usage = last.get("usage") if isinstance(last.get("usage"), dict) else {}
    return ImageCompletion(text, actual, hashes, returncode, terminal, error is None, error, usage, stdout)


def _image_paths(images: list[Path], model: str, timeout: float) -> list[Path]:
    if not 1 <= len(images) <= 3 or not 10 <= timeout <= 120:
        raise ValueError("image reviews need 1-3 images and a 10-120 second timeout")
    if not model or "/" not in model or any(char.isspace() for char in model):
        raise ValueError("image review model must be an explicit provider/model identifier")
    paths = [path.resolve(strict=True) for path in images]
    if any(not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES for path in paths):
        raise ValueError("image inputs must be regular files no larger than 4 MiB")
    return paths


def _decoded(value: str | bytes | None) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else value or ""


def _run_with_policy(backend: OmpBackend, argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    # Global MCP discovery may still start; --no-tools plus --no-extensions excludes model use.
    with tempfile.TemporaryDirectory(prefix="3d-omp-image-policy-") as directory:
        policy = Path(directory) / "config.yml"
        policy.write_text("mcp:\n  enableProjectConfig: false\nretry:\n  modelFallback: false\n")
        os.chmod(policy, 0o600)
        argv[-1:-1] = ["--config", str(policy)]
        try:
            return backend._run(argv, timeout)
        except Exception as exc:
            cause = exc.__cause__
            if not isinstance(cause, subprocess.TimeoutExpired):
                raise
            return subprocess.CompletedProcess(argv, 124, _decoded(cause.stdout), _decoded(cause.stderr))


def complete_images(backend: OmpBackend, system: str, user: str, *, images: list[Path],
                    model: str, timeout: float = 90.0) -> ImageCompletion:
    """One native no-tools run; the caller owns durable request/result storage."""
    paths = _image_paths(images, model, timeout)
    expected = tuple(hashlib.sha256(path.read_bytes()).hexdigest() for path in paths)
    backend._require_binary(backend.binary)
    argv = backend._argv(system, user, model, ())
    argv[-1:-1] = ["--no-context-files", "--no-pty", "--max-time", str(int(timeout) - 5),
                  *(f"@{path}" for path in paths)]
    proc = _run_with_policy(backend, argv, timeout)
    result = replace(inspect_receipt(proc.stdout or "", proc.returncode, expected, model),
                     native_stderr=proc.stderr or "")
    current = tuple(hashlib.sha256(path.read_bytes()).hexdigest() for path in paths)
    if current != expected:
        return replace(result, usable=False, error="input images changed during review")
    return result
