"""Last line of defence against secrets and oversized payloads in an event.

Producers sanitise their own data (they know its shape); this masks the common secret shapes in
whatever text still reaches the queue and bounds sizes so a runaway producer cannot fill the disk.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict

MAX_TEXT = 2048
MAX_DATA = 8192
MAX_KEY = 256

_SECRET_PATTERNS = (
    (re.compile(r"(?i)\b(authorization|proxy-authorization)\s*[:=]\s*\S+(?:\s+\S+)?"), r"\1: [masked]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 [masked]"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY)[A-Z0-9_]*)\s*[=:]\s*\S+"),
     r"\1=[masked]"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token)\b\s*[=:]\s*\S+"), r"\1=[masked]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,})\b"),
     "[masked-token]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), "[masked-private-key]"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"), "[masked-bot-token]"),
)


def mask_secrets(text: str) -> str:
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _mask_any(value: Any) -> Any:
    if isinstance(value, str):
        return mask_secrets(value)
    if isinstance(value, dict):
        return {str(k): _mask_any(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_any(v) for v in value]
    return value


def sanitize_data(data: Dict[str, Any]) -> Dict[str, Any]:
    """Secrets masked; when the JSON is bigger than MAX_DATA the data is replaced by a truncation note."""
    masked = _mask_any(data)
    text = json.dumps(masked, ensure_ascii=False, default=str)
    if len(text) <= MAX_DATA:
        return masked
    return {"truncated": True, "original_bytes": len(text), "head": clip(text, MAX_DATA // 2)}
