"""Native image receipts, not a model's claim, bind a bounded image review."""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ai.backends import OmpBackend


def stream(image: bytes, *, stop: str = "stop", terminal: bool = True) -> str:
    rows = [
        {"type": "message_end", "message": {"role": "user", "content": [
            {"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(image).decode()},
        ]}},
        {"type": "message_end", "message": {"role": "assistant", "provider": "anthropic",
         "model": "claude-sonnet-5-5", "stopReason": stop, "content": [{"type": "text", "text": "{}"}]}},
    ]
    if terminal:
        rows.append({"type": "agent_end", "isTerminal": True})
    return "\n".join(json.dumps(row) for row in rows)


def run_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, code: int = 0,
             native: str | None = None) -> tuple[Any, list[str]]:
    frame = tmp_path / "raw.jpg"
    frame.write_bytes(b"the immutable jpeg bytes")
    backend = OmpBackend("/fake/omp")
    seen: list[str] = []
    monkeypatch.setattr(backend, "_require_binary", lambda _binary: None)

    def run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen.extend(argv)
        assert "modelFallback: false" in Path(argv[argv.index("--config") + 1]).read_text()
        return subprocess.CompletedProcess(argv, code, native or stream(frame.read_bytes()), "")

    monkeypatch.setattr(backend, "_run", run)
    result = backend.complete_images("system", "question", images=[frame],
                                     model="anthropic/claude-sonnet-5-5", timeout=90)
    return result, seen


def test_exact_native_image_receipt_is_required_and_tools_are_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, argv = run_call(tmp_path, monkeypatch)
    assert result.usable
    assert result.image_sha256 == (hashlib.sha256(b"the immutable jpeg bytes").hexdigest(),)
    assert result.model == "anthropic/claude-sonnet-5-5"
    assert "--no-tools" in argv and "--tools" not in argv
    assert "--no-session" in argv and "--no-context-files" in argv
    assert "--no-pty" in argv and "--max-time" in argv
    assert f"@{tmp_path / 'raw.jpg'}" in argv
    assert argv[-1] == "question"


@pytest.mark.parametrize("code,native,reason", [
    (1, None, "exit"),
    (0, stream(b"different image"), "images"),
    (0, stream(b"the immutable jpeg bytes", stop="error"), "assistant"),
    (0, stream(b"the immutable jpeg bytes", terminal=False), "terminal"),
    (0, "{\"verdict\":\"CONFIRMED_FAILURE\"}", "terminal"),
])
def test_partial_failed_or_unbound_answers_never_authorize_a_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, native: str | None, reason: str,
) -> None:
    result, _ = run_call(tmp_path, monkeypatch, code=code, native=native)
    assert not result.usable
    assert reason in result.error


def test_unexpected_tool_call_invalidates_image_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = stream(b"the immutable jpeg bytes").splitlines()
    rows.insert(-1, '{"type":"tool_execution_start","toolName":"read"}')
    native = "\n".join(rows)
    result, _ = run_call(tmp_path, monkeypatch, native=native)
    assert not result.usable and "tool" in result.error
