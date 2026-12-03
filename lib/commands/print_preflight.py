"""3d print-preflight — checks a G-code must pass before it is started on a printer.

WHAT: every offline G-code gate, then the printer-side checks: thumbnails present; every move
  inside the printer's axis travel and the plate inside the printable area (issue #101, the
  `3d gcode-bounds` checks); no object prints a layer on nothing (`3d gcode-overhangs`); every
  slicer warning for this exact G-code recorded and resolved or accepted with a reason
  (`3d slice-warnings`, NAME.slice-warnings.json); each object prints on its recipe's heads
  layer by layer (issue #103, needs the project 3MF: --source-3mf or NAME.3mf next to the
  G-code); the declared visible sides are clean (`3d visible-faces --gcode`, with --visible);
  with --printer, the printer is free and every head the G-code uses is loaded with the
  colour/material the G-code expects (per-head data from Moonraker print_task_config, i.e. the
  Snapmaker U1); with --source-3mf, `3d halves-check` on the source 3MF; the PrintOps material
  gates (issue #164: filament temperature window, loaded spool, remaining weight, drying,
  nozzle, maintenance, enclosure, plate, printer profile) against 3d-api's state or an offline
  snapshot. One PASS/WARN/FAIL/SKIP/UNVERIFIED line per check; a SKIP names the missing input,
  an UNVERIFIED names the missing PrintOps data.

WHY: `3d printer start` runs exactly this and refuses on FAIL (issue
  https://github.com/alex-mextner/3d-cli/issues/96); running it alone answers "is this file
  ready to go on that printer?" without touching anything. It only READS from the printer.

INVARIANTS: stdlib-only at import time; printer_ops imported lazily inside the helpers and run().
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from cli.registry import Command
from errors import GateFailure, InputNotFound, UsageError

if TYPE_CHECKING:  # typing-only: printer_ops stays a lazy import inside the helpers
    from printer_ops.base import PrinterStatus
    from printer_ops.devices import Device
    from printer_ops.move_bounds import Limits
    from printer_ops.preflight import Check

USAGE = """3d print-preflight FILE.gcode [--printer NAME] [--axis-limits X0:X1,Y0:Y1|NAME] [--source-3mf FILE.3mf]
                   [--visible [OBJ:]SPEC]... [--bridge-max MM] [--printops-api URL] [--offline]
                   [--printops-snapshot FILE] [--accept preset_match|mix_calibration|spool_in_sync --reason TEXT] [--json] [--secs S]
                   [--no-bed-move] [--colour-delta-e N] [--fix [--fix-max-delta-e N]]
  Read-only checks before a print (the one write is opt-in: --fix). `3d printer start` runs the same checks and refuses on FAIL.
  Every G-code gate runs; one whose input is missing is SKIP and says what to pass.

  thumbnails   preview images required by the G-code's `; thumbnails =` spec (48x48, 96x96 and
               300x300 PNG when it names none) are present; a FAIL names the exact
               `3d gcode-thumbnails add FILE` command, `--fix` runs it
  printer      (--printer) the printer is not printing / paused / busy / unreadable
  bed          (--printer with watch.bed.enabled) the camera sees the bed clear and the build
               plate on: objects or no plate FAIL, cannot tell WARN (`3d printer bed --help`). On
               a printer with watch.bed.auto_view (the U1: its camera sees 15 % of the plate at
               the Z 200 rest) an idle printer's bed is moved in Z only to where the whole plate
               is in view, judged there and put back; the line names the Z used. Never while
               printing/paused, never homing; --no-bed-move judges at the current Z
  slot Tn      (--printer, per-head printers such as the Snapmaker U1) each head the G-code
               uses is loaded, its material equals `; filament_type` for that tool (a
               mismatch is always a FAIL) and its colour is within --colour-delta-e of
               `; filament_colour` (CIEDE2000, default 10; the line shows the distance: the
               beige #E8D8B0 sliced for a head reporting #FEE5A5 is ΔE 6.4 and passes)
  axis travel  every G0-G3 move (arcs by their real extremes, start/end G-code included)
               stays inside the printer's X/Y limits; SKIP when the limits are unknown
  print area   plate moves stay inside the G-code's `; printable_area`; no extruding path
               through `; bed_exclude_area` (vendor `;TYPE:Custom` blocks exempt; Bambu:
               everything outside its object blocks, wipe tower and features)
  macros       every macro the G-code calls is in the printer's trusted_macros
  overhangs    `3d gcode-overhangs`: no object prints more than 100 mm2 on nothing (FAIL);
               small ceilings and edge step-outs are WARN; bridges up to --bridge-max, else the
               printer's bridge_max_mm (--printer / --axis-limits NAME), else 15 mm
  slicer warn  NAME.slice-warnings.json (`3d slice-warnings record`) exists, matches the
               G-code's SHA-256, and every warning in it is accepted with a reason
  head seq     every object prints each layer on the heads its filaments call for (#103);
               needs the project 3MF: --source-3mf, else NAME.3mf next to NAME.gcode
  visible      (--visible) `3d visible-faces --gcode`: no support / sag on visible sides
  halves       (--source-3mf) `3d halves-check FILE.3mf` passes

  PrintOps material gates (issue #164) for the target printer: --printer / --axis-limits NAME,
  else the one fleet printer whose model is the G-code's `; printer_model`. Without PrintOps
  data a check is UNVERIFIED (never PASS). Levels (block → FAIL, warn → WARN, off) and limits:
  fleet/policy.yaml `gates:`.
  printops               where the PrintOps state came from (3d-api, snapshot + age, fleet only)
  printer_profile_match  `; printer_model` is the target printer's model
  nozzle_compat          `; nozzle_diameter` = the installed nozzle; positive required_nozzle_HRC
                         <= its material's nominal hardness (unknown -> UNVERIFIED).
                         Independently, abrasive flags/markers require a policy abrasive_ok
                         nozzle; a false spool flag cannot hide a positive marker.
                         Malformed marker data -> UNVERIFIED unless valid positive evidence
                         establishes abrasiveness.
  filament_temp_range    nozzle/bed temperatures (footer + M104/M109/M140/M190) inside the
                         loaded filament's nozzle_temp_min..max / bed_temp_min..max
  loaded_filament_match  the slot's spool: material = `; filament_type` (FAIL), colour ΔE2000
                         vs `; filament_colour` (WARN/FAIL, thresholds per project), vendor (WARN);
                         colour is UNVERIFIED when the slice recorded "no filament colors found in
                         projects" (an STL slice: the footer colour is the profile default)
  slot_binding_known     every used slot has a spool in the ledger (WARN: usage not booked)
  spool_in_sync          Spoolman and PrintOps agree about the loaded spool (weight, slot, location):
                         a typed weight, a clash or an unknown location FAILs, bookkeeping that is
                         only late (usage just booked, a spool not processed yet) WARNs; fix with
                         `3d printops spool drift --heal`. Override: --accept spool_in_sync --reason
  filament_sufficient    `; filament used [g]` + purge + margin vs the spool's remaining
                         interval: FAIL above it, WARN "weigh" inside it
  drying_due             the spool's drying state: wet FAIL, due WARN
  maintenance_due        the head is usable (fleet/printers.yaml), no open faults
  enclosure_material     ABS/ASA/PC/PA... on an open printer (WARN)
  plate_material         `; curr_bed_type` is a plate on hand; no bad material/plate pair (WARN)
  preset_match           `; printer_settings_id`/`; print_settings_id` = the fleet `slicer:` presets;
                         default/outer wall acceleration = the resolved process preset (#293);
                         with the bound spool's `slicer_filament_preset`: `; filament_settings_id`,
                         `; filament_flow_ratio`, `; pressure_advance`, `; enable_pressure_advance`
                         = that filament preset (#506). Override: --accept preset_match --reason
  mix_calibration        every mixed filament the project 3MF's plate prints (needs --source-3mf or
                         NAME.3mf next to the G-code; no line without one or without mixes) has a
                         current `mix_color` record for the printer in 3d-api (#418): never
                         measured, stale (a filament was re-measured later) or expired -> WARN naming
                         `3d mix tester --target '#RRGGBB' --printer NAME`; measured ΔE to the part's
                         model colour above gates `mix_color.max_delta_e` -> hard (WARN, FAIL under `block`)

Options:
  --printer NAME          a printer from printer-devices.yaml (see `3d printer list`); its state
                          is read (never changed); Moonraker printers also report axis limits
                          and physical filament sensors for the G-code's used heads. An absent,
                          disabled or unreadable presence sensor FAILs. Motion-only encoders
                          cannot verify static presence; unused heads and RFID are not required.
  --axis-limits SPEC      X/Y travel as X0:X1,Y0:Y1, or a printer NAME whose axis_limits come
                          from printer-devices.yaml (no network); overrides --printer's limits
  --source-3mf FILE       the project 3MF the G-code was sliced from: head-sequence + halves-check
  --visible [OBJ:]SPEC    visible side for `3d visible-faces --gcode` (x<V, y>V, all; repeatable)
  --bridge-max MM         longest span the overhangs gate counts as a bridge; overrides the
                          printer's bridge_max_mm in printer-devices.yaml (default 15)
  --printops-api URL      3d-api for the PrintOps gates (default: $PRINTOPS_API, else `api:` in
                          ~/.config/3d-cli/printops.yaml; token from $PRINTOPS_TOKEN / that file)
  --offline               no network at all: the printer is not contacted (its fleet profile is
                          used) and the PrintOps state comes from the snapshot file; not with --printops-api
  --printops-snapshot F   snapshot for --offline (default: $PRINTOPS_SNAPSHOT, else
                          ~/.cache/3d-cli/printops-snapshot.json; `3d printops gates snapshot`)
  --accept CHECK          turn the FAIL of preset_match (printing with other presets on purpose),
                          mix_calibration (a measured mix too far from the part's colour; the
                          acceptance is also logged in 3d-api, needs a write token) or spool_in_sync
                          (Spoolman and PrintOps disagree about the loaded spool, and you know why)
                          into a WARN that carries --reason; only those three; needs --reason TEXT
  --reason TEXT           why the accepted mismatch is printed
  --no-bed-move           the bed line judges at the current Z: the printer's bed is not moved
  --colour-delta-e N      slot Tn colour tolerance, CIEDE2000 (default 10)
  --fix                   first add the thumbnails the G-code lacks, in place (header only: the toolpath
                          is unchanged, mtime kept, a current slice-warnings record follows the new
                          SHA-256); with a live --printer then also rewrite `; filament_colour` /
                          `; extruder_colour` of
                          every tool the G-code uses to the colour the printer reports, in the G-code and
                          its project 3MF (--source-3mf, else NAME.3mf beside it; Metadata/
                          project_settings.config), keeping mode/mtime; NAME.slice-warnings.json and
                          NAME.manifest.json follow; old and new sha256 of each file are printed to
                          stderr. A head whose colour is further than --fix-max-delta-e away is refused
                          (another filament, nothing written). Then the checks run. The only option
                          that writes (re-upload the file after it: its hash changed). Without a live
                          --printer (none given, --offline, an offline printer) only the thumbnails are
                          added and stderr says the colours were not aligned
  --fix-max-delta-e N     the largest ΔE --fix rewrites across (default 30)
  --json                  JSON report on stdout
  --secs S                Creality: seconds to listen for pushed state (default 3)

Exit: 0 PASS or WARN (UNVERIFIED lines included), 1 FAIL, 2 usage / missing file.

Examples:
  3d print-preflight out/part.gcode
  3d print-preflight out/part.gcode --printer u1
  3d print-preflight out/base.gcode --printer u1 --source-3mf print/base.3mf
  3d print-preflight out/roof.gcode --printer k1se --secs 5
  3d print-preflight out/roof.gcode --axis-limits -5:229,-0.5:227
  3d print-preflight print/k1se/k1_base_4_v3.gcode --axis-limits k1se
  3d print-preflight out/walls.gcode --visible 'WALL*:y<104.8'
  3d print-preflight out/plate.gcode --printer u1 --fix          # same beige PETG, other hex: rewrite + sha256s
  3d print-preflight out/part.gcode --printer u1 --json | jq '.checks[] | select(.status=="FAIL")'
  3d print-preflight out/part.gcode --printer u1 --printops-api http://192.168.0.39:8765
  3d print-preflight out/part.gcode --offline     # slicer hook: PrintOps snapshot, no network
  3d print-preflight out/plate.gcode --printer k1se --accept preset_match --reason 'stock flow on purpose'"""


_VALUE_OPTIONS = ("--printer", "--source-3mf", "--secs", "--axis-limits", "--visible", "--bridge-max",
                  "--printops-api", "--printops-snapshot", "--accept", "--reason", "--colour-delta-e",
                  "--fix-max-delta-e")
_FLAG_OPTIONS = ("--json", "--offline", "--no-bed-move", "--fix")


@dataclass
class _Target:
    """What the checks run against: the printer's device/status/limits, or an offline stand-in."""

    device: Device | None
    status: PrinterStatus | None
    limits: Limits | None
    limits_source: str
    trusted: frozenset[str]


def _record_flag_or_positional(a: str, pos: list[str], opts: dict[str, str]) -> None:
    """One argv token that takes no value: a flag, the G-code path, or an unknown option."""
    if a in _FLAG_OPTIONS:
        opts[a] = "1"
    elif a.startswith("--"):
        raise UsageError(f"unknown option {a}", command="print-preflight",
                         remediation=["See `3d print-preflight --help`."])
    else:
        pos.append(a)


def _parse_args(argv: list[str]) -> tuple[list[str], dict[str, str], list[str]]:
    """argv -> (positionals, options by flag, repeatable --visible values)."""
    pos: list[str] = []
    opts: dict[str, str] = {}
    visible: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a not in _VALUE_OPTIONS:
            _record_flag_or_positional(a, pos, opts)
            i += 1
            continue
        if i + 1 >= len(argv):
            raise UsageError(f"{a} needs a value", command="print-preflight")
        if a == "--visible":
            visible.append(argv[i + 1])
        else:
            opts[a] = argv[i + 1]
        i += 2
    return pos, opts, visible


def _resolve_inputs(pos: list[str], opts: dict[str, str]) -> tuple[Path, Path | None]:
    """The G-code and the optional source 3MF, both required to exist."""
    if len(pos) != 1:
        raise UsageError(f"expected one G-code file, got {len(pos)}", command="print-preflight")
    gcode = Path(pos[0])
    if not gcode.is_file():
        raise InputNotFound(str(gcode), command="print-preflight")
    source = Path(opts["--source-3mf"]) if "--source-3mf" in opts else None
    if source is not None and not source.is_file():
        raise InputNotFound(str(source), command="print-preflight")
    return gcode, source


def _offline_profile(opts: dict[str, str], printer: str | None, offline: bool) -> Device | None:
    """The static profile standing in for --printer when it is offline or --offline is given.

    Such a printer is never contacted: its profile replaces --printer, and an explicit --axis-limits
    replaces only its limits. Mutates `opts` accordingly."""
    from printer_ops.devices import get_device

    profile = get_device(printer, offline_ok=True) if printer is not None else None
    if profile is None or not (offline or profile.access == "offline"):
        return None
    del opts["--printer"]
    opts.setdefault("--axis-limits", profile.name)
    return profile


def _static_device(opts: dict[str, str], profile: Device | None) -> tuple[Device | None, frozenset[str]]:
    """Device and trusted macros known without contacting a printer."""
    from printer_ops import device_for, trusted_macros_for

    if profile is not None:
        return profile, profile.trusted_macros
    if "--printer" in opts:
        return None, frozenset()
    spec = opts.get("--axis-limits")
    return device_for(spec), trusted_macros_for(spec)


def _fix_thumbnails(gcode: Path) -> None:
    """--fix: add the missing thumbnails in place before the checks run."""
    from slicing.thumbnails import fix_in_place

    fixed = fix_in_place(gcode)
    if fixed is not None:
        print(f"--fix: added {', '.join(map(str, fixed.added))} to {gcode}", file=sys.stderr)


def _fix_colours(gcode: Path, source: Path | None, status: PrinterStatus, opts: dict[str, str]) -> None:
    """--fix: rewrite the file to the loaded colours before the checks run (report on stderr)."""
    from printer_ops.colour_fix import DEFAULT_FIX_MAX_DELTA_E, fix_to_loaded, parse_delta_e

    limit = parse_delta_e(opts.get("--fix-max-delta-e"), "--fix-max-delta-e", DEFAULT_FIX_MAX_DELTA_E,
                          command="print-preflight")
    fixed = fix_to_loaded(gcode, status, source, limit, command="print-preflight")
    print("\n".join(fixed.lines()) if fixed else "--fix: the loaded colours already equal the G-code's",
          file=sys.stderr)


def _connect(opts: dict[str, str], profile: Device | None, gcode: Path, source: Path | None) -> _Target:
    """Device, live status, axis limits and trusted macros for the run; reads the printer if --printer
    (and, with --fix, rewrites the file to the loaded colours)."""
    from printer_ops import adapter_by_name, limits_from_option
    from printer_ops.filament_sensors import with_filament_status

    device, trusted = _static_device(opts, profile)
    limits: Limits | None = None
    limits_source = "no --printer or --axis-limits given"
    if "--axis-limits" in opts:
        limits, limits_source = limits_from_option(opts["--axis-limits"], command="print-preflight")
    if "--printer" not in opts:
        if "--fix" in opts:
            print("--fix: no live --printer, the colours were not aligned (thumbnails only)", file=sys.stderr)
        return _Target(device, None, limits, limits_source, trusted)
    adapter = adapter_by_name(opts["--printer"], secs=opts.get("--secs"), command="print-preflight")
    status = with_filament_status(adapter, adapter.status())
    if "--fix" in opts:
        _fix_colours(gcode, source, status, opts)
    if "--axis-limits" not in opts:
        limits, limits_source = adapter.axis_limits()
    # this printer's macros only, whatever --axis-limits names
    return _Target(adapter.device, status, limits, limits_source, adapter.trusted_macros)


def _bed_line(opts: dict[str, str], device: Device | None) -> Check | None:
    """The camera bed line, only for a real --printer whose device is known."""
    if "--printer" not in opts or device is None:
        return None
    from printer_ops.preflight import check_bed

    return check_bed(device, move="--no-bed-move" not in opts)


def run(argv: list[str]) -> int:
    if not argv:
        print(USAGE)
        return 1
    if argv[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    pos, opts, visible = _parse_args(argv)
    gcode, source = _resolve_inputs(pos, opts)

    from printer_ops import bridge_max_for
    from printer_ops.colour_fix import DEFAULT_SLOT_DELTA_E, parse_delta_e
    from printer_ops.preflight import FAIL, run_preflight
    from printer_ops.printops_checks import context_from_options

    colour_de = parse_delta_e(opts.get("--colour-delta-e"), "--colour-delta-e", DEFAULT_SLOT_DELTA_E,
                              command="print-preflight")
    printer = opts.get("--printer")
    offline = "--offline" in opts
    profile = _offline_profile(opts, printer, offline)
    if "--fix" in opts:
        _fix_thumbnails(gcode)
    printops = context_from_options(printer, opts.get("--axis-limits"), api=opts.get("--printops-api"),
                                    offline=offline, snapshot=opts.get("--printops-snapshot"),
                                    command="print-preflight", accept=opts.get("--accept"),
                                    reason=opts.get("--reason"))
    target = _connect(opts, profile, gcode, source)
    bed = _bed_line(opts, target.device)
    bridge, bridge_source = bridge_max_for(opts.get("--bridge-max"), target.device, command="print-preflight")
    report = run_preflight(gcode, status=target.status, source_3mf=source, axis_limits=target.limits,
                           limits_source=target.limits_source, trusted_macros=target.trusted, visible=visible,
                           bridge_max=bridge, bridge_source=bridge_source, bed=bed, printops=printops,
                           colour_delta_e=colour_de)
    print(json.dumps(report.to_json(), indent=1) if "--json" in opts else report.render())
    if report.overall == FAIL:
        raise GateFailure("preflight FAIL", command="print-preflight", silent=True)
    return 0


COMMAND = Command(
    name="print-preflight",
    group="SLICING",
    summary="read-only checks before a print: every G-code gate (bounds, overhangs, slicer warnings, heads, "
    "thumbnails) + printer state + PrintOps material gates",
    usage=USAGE,
    run=run,
)
