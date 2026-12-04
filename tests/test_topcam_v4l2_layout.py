"""The packed Linux query-menu ABI must survive strict warning policy on Python 3.14+."""

from __future__ import annotations
import os
from pathlib import Path
import subprocess
import sys


def test_packed_menu_imports_without_deprecation_and_keeps_kernel_abi() -> None:
    root = Path(__file__).resolve().parents[1]
    code = """import ctypes
from topcam.v4l2 import QueryMenu, _MenuUnion
assert ctypes.sizeof(_MenuUnion) == 32
assert ctypes.alignment(_MenuUnion) == 1
assert ctypes.sizeof(QueryMenu) == 44
assert ctypes.alignment(QueryMenu) == 1
assert [getattr(QueryMenu, n).offset for n in ('id','index','u','reserved')] == [0,4,8,40]
"""
    proc = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", code],
        env={**os.environ, "PYTHONPATH": str(root / "lib")},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
