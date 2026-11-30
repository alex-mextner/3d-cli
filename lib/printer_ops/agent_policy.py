"""agent_policy.py — the ONE cancel/pause policy text every printer-agent prompt carries (Refs #789).

WHY: the owner's order of 2026-11-30 (AGENTS.md "Cancelling a print") must reach an AI agent whatever harness runs
  it: the temporary printer agent (omp, its role file), a subscribed session (`3d printer subscribe`, any harness
  behind `tg-ctl omp-live`), a `--steer` target and the bed-free answer all get their words from the builders that
  call `policy_lines()`, so the rule is written once and no route can lack it.

INVARIANTS: stdlib only, no braces (the temporary agent's role is a `str.format` template).
"""

from __future__ import annotations

OWNER_CANCEL_POLICY = (
    "NEVER cancel a print: not with `3d printer cancel`, the Moonraker/Creality API, a UI, G-code or a macro "
    "(CANCEL_PRINT, SDCARD_RESET_FILE, an alias of one). Only the owner's FRESH, EXPLICIT words in this conversation "
    "naming the exact printer AND the job running now allow it; an earlier permission to print, a detector finding "
    "and `--yes` are not consent. A print that looks lost is PAUSED (`3d printer -n NAME pause`) and the owner is "
    "told with the evidence; never resume or cancel it yourself. A failed pause is an alert, never a cancel."
)


def policy_lines() -> list[str]:
    """The policy as the prompt lines every agent message/role appends."""
    return ["Cancel policy (owner order 2026-11-30): " + OWNER_CANCEL_POLICY]
