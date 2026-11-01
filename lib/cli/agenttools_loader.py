"""agenttools_loader.py — imports the vendored agent-tools `agenttools_subscriptions` library.

WHAT: `load_subscriptions()` puts `lib/vendor` on `sys.path` (once, in front: the copy stamped in
  `lib/vendor/VERSION` must win over any other `agenttools_subscriptions` on the machine) and returns the
  imported package. Any failure — a missing directory, a damaged or half-synced file, a Python too old for
  it — surfaces as ONE error type, `SubscriptionsUnavailable`, with the cause in its message.

WHY: the printer alert chain (`printer_ops/agentsub.py`) is built on this library, and an alert must never be
  lost because the library cannot be loaded: the callers catch `SubscriptionsUnavailable` and fall through
  to the `tg` fallback instead of letting an ImportError escape into the watch loop.

WHY VENDORED: see `scripts/sync_agenttools_subscriptions.py` (3d-cli CI cannot reach agent-tools).
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType

from errors import ThreeDError

PACKAGE = "agenttools_subscriptions"
VENDOR_DIR = Path(__file__).resolve().parent.parent / "vendor"


class SubscriptionsUnavailable(ThreeDError):
    """The vendored library cannot be imported (missing, corrupt, incompatible)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, remediation=["Re-sync the vendored copy: python3 scripts/sync_agenttools_subscriptions.py"])


def _forget_partial_import() -> None:
    """A failed import leaves half-initialised submodules behind; drop them so the next attempt starts clean."""
    for name in [n for n in sys.modules if n == PACKAGE or n.startswith(f"{PACKAGE}.")]:
        del sys.modules[name]


def load_subscriptions(vendor_dir: Path | None = None) -> ModuleType:
    """The `agenttools_subscriptions` package from `vendor_dir` (default `lib/vendor`)."""
    root = vendor_dir or VENDOR_DIR
    if not (root / PACKAGE / "__init__.py").is_file():
        raise SubscriptionsUnavailable(f"{PACKAGE} is not at {root / PACKAGE} (run scripts/sync_agenttools_subscriptions.py)")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        return importlib.import_module(PACKAGE)
    except Exception as exc:  # SyntaxError, ImportError, anything a damaged copy can raise
        _forget_partial_import()
        raise SubscriptionsUnavailable(f"{PACKAGE} in {root} cannot be imported: {exc.__class__.__name__}: {exc}") from exc
