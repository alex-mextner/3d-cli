"""Inspect or record plate washing without changing any printer state."""

from __future__ import annotations
from cli.registry import Command

USAGE = """3d plate-care status|washed|reported-recent --printer NAME [--at ISO] [--note TEXT] [--json]
  Explicit policy: ~/.config/3d-cli/plate-care.json (mounted plate, no-glue materials,
  max_prints and max_days). PLA/TPU policy is not applied to other materials/plates.
  washed records owner-confirmed washing (now, or --at); reported-recent preserves
  an UNKNOWN exact wash date. Never invent a wash from a photo or a print failure.
  status uses native print history. Reminders are advisory, not proof of dirt.
"""


def run(argv: list[str]) -> int:
    import argparse
    import json
    from printer_ops import plate_care, glue

    if not argv or argv == ["--help"]:
        print(USAGE)
        return 0 if argv else 1
    p = argparse.ArgumentParser(prog="3d plate-care")
    p.add_argument("action", choices=["status", "washed", "reported-recent"])
    p.add_argument("--printer", required=True)
    p.add_argument("--at")
    p.add_argument("--note", default="")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    if a.action == "reported-recent" and a.at:
        from errors import UsageError

        raise UsageError("reported-recent must not pretend to know an exact --at date")
    if a.action == "status":
        result = plate_care.evaluate(a.printer)
    else:
        result = plate_care.record(
            a.printer,
            at=glue.parse_at(a.at) if a.at else None,
            recent=a.action == "reported-recent",
            note=a.note,
        )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


COMMAND = Command(
    name="plate-care",
    group="PRINTERS",
    summary="Record plate cleaning and inspect maintenance reminders",
    usage=USAGE,
    run=run,
)
