"""3d printer — drive configured physical printers: list, status, upload, start, slot, cancel, macro, aliases, watch, vision, bed, subscribe, agent, todo.

WHAT: talks to the printers named in printer-devices.yaml through a protocol adapter —
  `moonraker` (Klipper/Moonraker, Snapmaker U1) or `creality-stock` (Creality K1 family on
  stock firmware: HTTP upload + WebSocket 9999). `3d printers` (plural) is the MODEL spec
  registry; this command is about the machines on the LAN.

WHY: sending and starting a job was hand-written HTTP/WebSocket code per printer and per
  project (epic https://github.com/alex-mextner/3d-cli/issues/90). One command with one set
  of safety rules (issue #95) replaces those scripts.

SAFETY (enforced here, before any write):
  - upload only stores the file; it never starts a print;
  - start and cancel need --yes; cancel needs MORE: the owner's fresh explicit consent for that exact printer and
    job (typed --confirm-printer / --confirm-job; a flag is not approval, and no agent or monitor cancels, #789);
    start refuses a printing/paused/busy/unreadable printer,
    re-reads state immediately before the write, and runs `3d print-preflight` plus the camera
    `bed` check (printer_ops/bed.py; a FAIL blocks; --force needs the owner's Telegram hatch
    approval, printer_ops/force_hatch.py);
  - upload and start first add the thumbnails FILE lacks (48x48/96x96/300x300 PNG per its
    `; thumbnails =` spec) in place (lib/slicing/thumbnails.py `fix_in_place`): a G-code
    never reaches a printer screen without its preview;
  - a failed/timed-out start is reported as UNKNOWN and never resent automatically.

MACROS AND ALIASES (`-n NAME macro list|run`, `aliases`, `home`, `load`, ...): printer_ops/macro_cli.py and alias_cli.py;
  a macro is a checked passthrough, an alias a per-adapter/model/printer table entry (issue #718).

INVARIANTS: stdlib-only at import time (registry contract); printer_ops is imported lazily.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cli.registry import Command
from errors import InputNotFound, UsageError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from printer_ops.base import Adapter, PrinterStatus
    from printer_ops.devices import Device
    from printops.fleet import FleetPrinter

USAGE = """3d printer [-n NAME] <subcommand> [args]
  Drive the printers configured in printer-devices.yaml (user: ~/.config/3d-cli/,
  project: ./printer-devices.yaml) on top of the fleet registry fleet/printers.yaml in the
  3d-cli repo. Adapters: moonraker (Klipper/Moonraker, Snapmaker U1), creality-stock
  (Creality K1 family on stock firmware). Fleet printers with access `offline` (other
  people's) are listed but never contacted; `read-only` ones refuse upload/start/cancel.

  list [--json]                        every fleet + configured printer: owner, access,
                                       model, address, heads (unusable ones with reason)
  status NAME [--json] [--secs S]      state, job, progress, temperatures, loaded heads
                                       (everything about one printer — web UIs, queue, job
                                       history, settings: `3d printers show NAME`)
  upload NAME FILE.gcode [--as REMOTE] store the file on the printer; never starts a print.
                                       A FILE without its preview thumbnails gets them first (in
                                       place, sha256 printed: `3d gcode-thumbnails check FILE`)
  start NAME FILE.gcode --yes [--as REMOTE] [--source-3mf X.3mf] [--bridge-max MM] [--force] [--secs S]
                                       [--no-bed-move] [--watch] [--colour-delta-e N] [--fix-colour [--fix-max-delta-e N]]
                                       start a file that was uploaded before (also adds missing
                                       thumbnails to FILE in place: then upload FILE again); runs
                                       `3d print-preflight` first, plus the camera bed check
                                       (objects on the bed / plate missing FAIL) when the
                                       printer has watch.bed.enabled (an idle printer with
                                       watch.bed.auto_view has its bed moved in Z to where the
                                       camera sees the whole plate, and back: --no-bed-move).
                                       --watch: right after the start, begin `watch NAME --job --yes`
                                       in the background (it may PAUSE the job, never cancel it; it
                                       is opt-in: without it `start` prints the command to run)
                                       upload and start first check the glue on the bed: when a fresh
                                       layer is due they warn and ask "Glue applied? [y/N]" (`3d glue --help`)
  slot set NAME T<n> --material M --color #RRGGBB [--brand B] [--sub-type S] [--dry-run] [--force-official]
                                       [--secs S] [--json]
                                       write the filament one head shows it holds (U1: the touchscreen's
                                       SET_PRINT_FILAMENT_CONFIG, read back) so the printer's record equals
                                       what is loaded; T<n> is the label on the printer (T1..T4 = G-code
                                       T0..T3). Idle, `access: full` printers only; --dry-run prints the
                                       before/after and every rule that would refuse, writing nothing.
                                       `slot show NAME` reads the heads (see `3d printers filament --help`)
  cancel NAME --yes --confirm-printer NAME --confirm-job FILE.gcode
                                       OWNER ONLY: cancel the running/paused job; agents never run it without
                                       the owner's fresh explicit consent for that printer and job (use pause)
  evidence NAME [--job ID | --last] [--out DIR] [--gcode F] [--note T]
                                       after EVERY print (done/cancelled/failed): save the Moonraker
                                       history job + the klippy.log lines around its pauses/errors as
                                       DIR/<date>-<outcome>.md/.json, with the layer of each stop when
                                       --gcode is given; GET only (see `3d printer evidence --help`)
  guard NAME --job-id ID --yes         one-job automatic PAUSE on confirmed camera failure;
                                       local evidence only (see `3d printer guard --help`)
  watch NAME...|--all [options]        live read-only subscription: anomaly events to
                                       stdout JSONL / --exec / --steer SESSION / subscribers
                                       (see `3d printer watch --help`)
  watch NAME --job --yes [options]     guard ONE running print: every 60 s and at the first-layer /
                                       25/50/100 % checkpoints look at the plate (is the part still
                                       there?) and the printer's signals; on a lost print PAUSE
                                       it (never cancel; --on-fail auto|pause), save the frames + klippy lines to
                                       print/runs/, `tg call me --say`, tg with the frame. Start it
                                       right after `printer start`. Never moves an axis; --dry-run,
                                       --fixture (see `3d printer watch --job --help`). Also the
                                       PRINT-QUALITY monitor (stringing debris, lost bead pattern,
                                       uneven first layer): tg --photo warnings only, never a stop,
                                       and a monitor-report/ folder at the end; --no-quality
  supervise status|install|uninstall|quiet [NAME...|--all]
                                       the ON-DEMAND supervision: one systemd timer per owned printer
                                       (`ondemand`, below; no process between checks) whose one-shot check
                                       starts the watch and vision systemd user units only while a print runs,
                                       from the fleet registry, running without a login, waiting for a
                                       switched-off printer, catching every print start; `status` FAILs when a
                                       printing/answering printer is unsupervised
                                       (see `3d printer supervise --help`)
  ondemand NAME [--grace S] [--once]   the check itself (what the timer runs every 30 s, ~20 ms, RAM state only):
                                       one small request to the printer, starts the watch + vision workers
                                       while a print runs, stops them completely a grace period after it;
                                       --once shows what it sees (see `3d printer ondemand --help`)
  vision NAME [options]                camera failure detection (spaghetti, detached part, stale/dark camera)
                                       and print quality (stringing, lost bead pattern, uneven first layer:
                                       warnings only, --no-quality) into the same event sinks as watch; also
                                       `vision eval --pos P.. --neg N..`, `vision record NAME DIR [--timeout S]`,
                                       `vision fetch-model [--tier a|b|all]`, `vision fit-head ..`,
                                       `vision doctor` (read-only: does any service run --dry-run?)
                                       (see docs/commands/printer-vision.md)
  bed check|status|reference|calibrate|monitor NAME
                                       bed state from the camera: clear/occupied, build plate
                                       present/missing; `check NAME` is THE look at the bed: it moves
                                       an idle bed in Z only to where the camera sees the plate, judges
                                       a fresh frame (empty / objects / part-present, the changed
                                       share, annotated + raw frame) and puts the bed back (--no-move,
                                       --expect empty|part); `reference NAME --capture [--best-view]`
                                       takes the empty-bed reference, `reference NAME --refresh
                                       [--assume-empty WHY]` replaces a stale one (confident clear
                                       check, or your word); `reference NAME` lists them with id/status
                                       (valid|unvalidated|invalid|incompatible|stale|revoked) and
                                       whether the job watch may use them; `--show [--id ID|--z Z]
                                       [--sheet [OUT.jpg]]` shows the record, overlay and contact
                                       sheet; `--check [--id ID|--z Z] [--confirm-empty WHY]` validates
                                       the pixels; `--reset (--id ID|--z Z[,Z..]|--all) [--plate P]
                                       [--light on|off] [--why TEXT] [--delete --yes]` revokes the
                                       selected ones; `--capture --heights Z1,Z2,..` takes one lit,
                                       validated reference per height in one trip, all or nothing
                                       `calibrate NAME [--z-from A --z-to B --z-step S]` learns the
                                       plate's visible share per Z (idle printer, bed moved in Z only);
                                       `check NAME --assume-empty WHY` records that you looked: the
                                       preflight bed line passes for 60 min while no job starts
                                       (see `3d printer bed --help`)
  subscribe --session ID [..]          printer alerts go to that omp session (it looks at the
                                       frame, tells the user only if real); `unsubscribe`,
                                       `subscriptions [list|test]`; `--printer P --once --on
                                       bed-free`: one bed verdict when the running job ends
                                       (see `3d printer subscribe --help`)
  agent list|stop|handoff              the temporary per-printer omp agent that gets the alerts
                                       no live subscriber took (see `3d printer agent --help`)
  doctor [NAME|--all] [--fix] [--yes] [--json]
                                       diagnose (and with --fix repair) the printer's setup: Klippy,
                                       Moonraker, Spoolman link/CORS, active spool, camera, watch
                                       services (same as `3d printers doctor`; see `3d printers doctor --help`)
  todo list|add|done|dismiss|snooze|reopen|import   (alias: issues)
                                       the printer's to-do list: needed calibrations, due
                                       maintenance, repairs, manual tasks (3d-api; offline a
                                       JSONL buffer — see `3d printer todo --help`). A printer's
                                       problems are tasks of this list, not GitHub tickets.
  macro list|run MACRO [KEY=VALUE ...] [--yes] [--dry-run] [--offline]
                                       the macros the printer defines / run ONE macro (Klipper: any
                                       gcode_macro or extended command) with typed KEY=VALUE params;
                                       the exact line sent is printed. Names are identifiers, values
                                       one safe token; M112/EMERGENCY_STOP never; read-only/offline
                                       printers refuse; a macro outside the printer's trusted_macros
                                       and dangerous ones need --yes; motion/heating ones need an
                                       idle printer (PAUSE/RESUME style do not). CANCEL_PRINT is refused: a cancel is
                                       the owner's `cancel` command only.
                                       There is no raw `gcode` passthrough (see docs/commands/printer.md)
                                       (see `3d printer macro --help`)
  aliases [--json]                     what each alias below sends on this printer (-n NAME) or per
                                       adapter/model; `3d printer ALIAS --help` for one
  -n, --name NAME                      the printer for `todo`/`issues`, `macro`, `aliases` and the aliases:
                                       `3d printer -n u1 issues list`, `3d printer -n u1 home`
                                       (own aliases per printer: ~/.config/3d-cli/printer-aliases.yaml, ./printer-aliases.yaml)

Aliases (thin subcommands, need -n NAME; each maps per adapter/model to real macros and says so
when a model has none: `3d printer -n NAME ALIAS [args] [--yes] [--dry-run] [--offline]`):
  home [XYZ]                           home all axes, or only X/Y/Z (G28)
  level                                bed mesh (BED_MESH_CALIBRATE; Creality K1: stock G29)
  qgl | z-tilt                         quad gantry level / Z tilt adjust (printers that define them)
  pause | resume                       PAUSE / RESUME (allowed while a job runs)
  preheat MATERIAL | --nozzle C --bed C [--head T2]
                                       PLA|PETG|ABS|ASA|TPU typical temperatures (SET_HEATER_TEMPERATURE)
  cooldown                             TURN_OFF_HEATERS
  load T1..T4 | unload T1..T4          filament in/out: U1 AUTO_FEEDING per head; K1 LOAD_MATERIAL /
                                       QUIT_MATERIAL (no head); other Klipper LOAD_FILAMENT / UNLOAD_FILAMENT
  Snapmaker U1 only: level-heated [--bed C], clean-nozzle, park [T1..T4], idle-position [T1..T4],
                     purifier idle|cool|preheat|hot

Options:
  --json             list/status as JSON (status: normalized state + raw firmware payload)
  --secs S           Creality: seconds to listen on ws:9999 for pushed state (default 3)
  --as REMOTE        remote name stem (default: local name, spaces -> _); the stored name
                     always ends in -<sha256[:16]>.gcode; give start the same --as
  --yes              required for start, cancel and guard: you confirm the physical action
  --confirm-printer NAME, --confirm-job FILE
                     cancel only: the exact printer name and the job file on it, typed; not the owner's consent
  --force            ask to start despite preflight FAILs. NOT an override by itself: it needs the owner's
                     one-time Telegram approval (RIG_HATCH_REQUEST_3D_PRINTER_START_FORCE="<why>" sends
                     the request with the failing checks; without approval the start is refused).
                     Fix the cause of every FAIL instead — each forced case gets analysed
  --source-3mf FILE  the project 3MF the G-code was sliced from: head-sequence check + halves-check
                     (without it the head-sequence check uses NAME.3mf next to the G-code)
  --bridge-max MM    preflight overhangs gate: longest bridge; overrides the printer's
                     bridge_max_mm in printer-devices.yaml (default 15)
  --no-bed-move      start: the camera bed check judges at the current Z (the bed is not moved)
  --watch            start: launch `watch NAME --job --yes --gcode FILE` in the background once the printer
                     accepted the start (log in ~/.local/state/3d-cli/jobwatch/NAME.log)
  --colour-delta-e N start: slot Tn colour tolerance, CIEDE2000 (default 10; the preflight line shows the
                     distance; a material mismatch is always a FAIL)
  --fix-colour       start: first rewrite `; filament_colour` / `; extruder_colour` of every tool the file
                     uses to the colour the printer reports, in FILE and its project 3MF (--source-3mf,
                     else NAME.3mf beside it), keeping mtime/mode; slice-warnings and manifest follow;
                     old/new sha256 are printed; the fixed FILE is uploaded (its hash, so its stored
                     name, changed), then the preflight runs. A head whose colour is further than
                     --fix-max-delta-e (default 30) away is refused: another filament

Safety: start refuses while the printer is printing, paused, busy or unreadable, and when
the content-addressed remote file is missing, differs in size, or (Moonraker, read back)
differs in SHA-256 from FILE.gcode. Untrusted macros fail preflight. A start counts only
when the printer acknowledges it; otherwise, or when the state after it is unreadable, the
outcome is UNKNOWN and nothing is resent. Creality upload is refused while the printer is busy.

Examples:
  3d printer list
  3d printer list --json | jq '.[] | {name, access, heads: [.heads[] | select(.usable | not)]}'
  3d printer status u1
  3d printer status k1se --secs 5
  3d printer status u1 --json | jq '.slots[] | {label, color, material}'
  3d printer upload u1 out/part.gcode
  3d printer upload k1se "out/roof left.gcode" --as roof_left.gcode
  3d printer start u1 out/part.gcode --yes
  3d printer start u1 out/base.gcode --yes --source-3mf print/base.3mf
  3d printer start u1 out/plate.gcode --yes --fix-colour   # slicer beige != the screen's beige: rewrite, upload, start
  3d printer slot set u1 T3 --material PETG --color '#FEE5A5' --brand Elegoo --dry-run
  RIG_HATCH_REQUEST_3D_PRINTER_START_FORCE="roof overhang FAIL is a stale map, issue #N" \\
    3d printer start k1se out/roof.gcode --yes --force   # waits for the owner's Telegram tap
  3d printer cancel k1se --yes --confirm-printer k1se --confirm-job roof.gcode   # owner's say-so only
  3d printer evidence u1 --out projects/chekhov/print/runs --gcode print/chekhov.gcode
  3d printer watch u1 k1se --steer 01a12cd6
  3d printer start u1 print/part.gcode --yes --watch   # and the job is guarded from the first layer
  3d printer watch u1 --job --yes --gcode print/part.gcode --out print/runs
  3d printer bed check u1 --json
  3d printer vision u1 --once --save /tmp/u1.jpg
  3d printer vision u1
  3d printer subscribe --session 01a12cd6 --printer u1,k1se
  3d printer subscriptions
  3d printer agent list
  3d printer guard u1 --job-id 00006D --yes
  3d printer doctor --all
  3d printer doctor k1se --fix
  3d printer todo list u1
  3d printer -n k1se issues add --title "X belt squeaks" --type inspect"""

# Subcommands that take the printer as a positional NAME: `-n` is refused for them.
_NAME_AS_POSITIONAL = frozenset({
    "list", "status", "upload", "start", "slot", "cancel", "evidence", "watch", "supervise", "ondemand", "vision", "guard", "bed",
    "subscribe", "unsubscribe", "subscriptions", "agent", "doctor",
})
_VALUE = {"--secs", "--as", "--source-3mf", "--bridge-max", "--colour-delta-e", "--fix-max-delta-e",
          "--confirm-printer", "--confirm-job"}
_FLAGS = {"--json", "--yes", "--force", "--no-bed-move", "--fix-colour", "--watch"}


def _parse(argv: list[str], allowed: set[str], n_pos: int, sub: str) -> tuple[list[str], dict[str, str]]:
    pos: list[str] = []
    opts: dict[str, str] = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _VALUE and a in allowed:
            if i + 1 >= len(argv):
                raise UsageError(f"{a} needs a value", command="printer")
            opts[a] = argv[i + 1]
            i += 2
            continue
        if a in _FLAGS and a in allowed:
            opts[a] = "1"
        elif a.startswith("--"):
            raise UsageError(f"unknown option {a} for `printer {sub}`", command="printer",
                             remediation=["See `3d printer --help`."])
        else:
            pos.append(a)
        i += 1
    if len(pos) != n_pos:
        raise UsageError(f"`printer {sub}` takes {n_pos} positional argument(s), got {len(pos)}: {pos}",
                         command="printer", remediation=["See `3d printer --help`."])
    return pos, opts


def _adapter(name: str, opts: dict[str, str], *, write: bool = False) -> Adapter:
    """Adapter of printer `name`; `write` (upload/start/cancel) refuses a read-only printer."""
    from printer_ops import adapter_by_name

    if write:
        from printer_ops.base import PrinterRefused
        from printer_ops.devices import get_device

        device = get_device(name)
        if device.access != "full":
            raise PrinterRefused(f"{name} is {device.access} in {device.source}: upload/start/cancel refused",
                                 command="printer",
                                 remediation=[f"Only read it: 3d printer status {name}"])
    return adapter_by_name(name, secs=opts.get("--secs"))


def _fleet_facts(printer: FleetPrinter | None) -> dict[str, Any]:
    """The fleet-declared columns of a `printer list` row (empty facts when the printer is not in the fleet)."""
    from dataclasses import asdict

    if printer is None:
        return {"owner": None, "fleet": None, "heads": [], "ams": None, "enclosure": None,
                "chamber_heater": None, "plates": None}
    return {
        "owner": printer.owner,
        "fleet": str(printer.source),
        "heads": [asdict(h) for h in printer.heads],
        "ams": [asdict(u) for u in printer.ams] if printer.ams is not None else None,
        "enclosure": printer.enclosure,
        "chamber_heater": printer.chamber_heater,
        "plates": list(printer.plates) if printer.plates is not None else None,
    }


def _device_facts(device: Device | None) -> dict[str, Any]:
    """The device-derived columns of a `printer list` row (the device that would be contacted)."""
    if device is None:
        return {"adapter": None, "address": None, "settings": None}
    return {"adapter": device.adapter, "address": f"{device.host}:{device.port}", "settings": str(device.source)}


def _list_row(name: str, printer: FleetPrinter | None, device: Device | None) -> dict[str, Any]:
    """One `printer list` entry: fleet facts (owner, topology) + the device that would be contacted."""
    fleet = _fleet_facts(printer)
    dev = _device_facts(device)
    return {
        "name": name,
        "model": (device.model if device else None) or (printer.model if printer else None),
        "owner": fleet["owner"],
        "access": device.access if device else printer.access if printer else None,
        "adapter": dev["adapter"],
        "address": dev["address"],
        "settings": dev["settings"],
        "fleet": fleet["fleet"],
        "heads": fleet["heads"],
        "ams": fleet["ams"],
        "enclosure": fleet["enclosure"],
        "chamber_heater": fleet["chamber_heater"],
        "plates": fleet["plates"],
    }


def _print_no_printers() -> None:
    """The `printer list` hint when nothing is configured: where we looked and an example."""
    from printer_ops.devices import EXAMPLE, search_paths
    from printops.fleet import fleet_path

    print("No printers configured. Looked in:")
    for p in [fleet_path(), *search_paths()]:
        print(f"  {p}")
    print("\nCreate one of them, e.g.:\n" + EXAMPLE)


def _print_list_row(r: dict[str, Any]) -> None:
    """One human-readable `printer list` line plus its unusable-head and settings notes."""
    address = f"{r['adapter']} {r['address']}" if r["adapter"] else "- (never contacted)"
    heads = " | ".join(h["label"] + ("" if h["usable"] else " UNUSABLE") for h in r["heads"]) or "-"
    print(f"  {r['name']:<13} {r['owner'] or '-':<12} {r['access']:<9} {r['model'] or '-':<20} "
          f"{address:<31} {heads}")
    for h in r["heads"]:
        if not h["usable"]:
            print(f"      {h['label']}: {h['reason']}")
    if r["settings"] and r["settings"] != r["fleet"]:
        print(f"      device settings: {r['settings']}")


def _cmd_list(argv: list[str]) -> int:
    import json

    from printer_ops.devices import load_devices
    from printops.fleet import load_fleet

    _, opts = _parse(argv, {"--json"}, 0, "list")
    fleet = load_fleet()
    printers = fleet.printers if fleet else {}
    devices = load_devices()
    rows = [_list_row(n, printers.get(n), devices.get(n)) for n in sorted(set(printers) | set(devices))]
    if "--json" in opts:
        print(json.dumps(rows, indent=1, ensure_ascii=False))
        return 0
    if not rows:
        _print_no_printers()
        return 0
    print(f"  {'NAME':<13} {'OWNER':<12} {'ACCESS':<9} {'MODEL':<20} {'ADDRESS':<31} HEADS")
    for r in rows:
        _print_list_row(r)
    if fleet is not None:
        print(f"\nfleet: {fleet.path}")
    return 0


def _cmd_status(argv: list[str]) -> int:
    import json

    from printer_ops.render import render_status

    (name,), opts = _parse(argv, {"--json", "--secs"}, 1, "status")
    adapter = _adapter(name, opts)
    st = adapter.status()
    if "--json" in opts:
        print(json.dumps({"printer": name, "adapter": adapter.kind, **st.to_json()}, indent=1, default=str))
    else:
        print(render_status(name, adapter, st))
    return 0


def _local(path: str) -> Path:
    from pathlib import Path

    p = Path(path)
    if not p.is_file():
        raise InputNotFound(path, command="printer")
    return p


def _ensure_thumbnails(original: Path) -> None:
    """A G-code reaches a printer with its preview or not at all: add the missing thumbnails to FILE in place
    (atomic, mtime kept, the slice-warnings record follows) BEFORE the snapshot is hashed. The remote name is
    content-addressed, so the fixed bytes get a name of their own and `start` of the same FILE refers to them."""
    from printer_ops.base import file_sha256
    from slicing.thumbnails import fix_in_place

    old = file_sha256(original)
    res = fix_in_place(original)
    if res is not None:
        print(f"thumbnails: {original} lacked {', '.join(map(str, res.added))}; added in place "
              f"(sha256 {old[:12]}… -> {file_sha256(original)[:12]}…)")


def _glue_check(name: str, adapter: Adapter, gcode: Path | None = None) -> None:
    """Before anything is sent: is a fresh glue layer due on NAME's bed (printer_ops/glue.py, issue #762)?
    Warns, asks `Glue applied? [y/N]` on a terminal, never refuses. Prints are counted from the job history
    of the printer this command talks to."""
    from printer_ops.glue import adapter_history, check_before_print

    check_before_print(name, history_for=lambda _name: adapter_history(adapter), gcode=gcode)


def _log_start(name: str, remote: str) -> None:
    """3d's own start log: the glue count when the printer's history cannot be read."""
    from printer_ops.print_log import record_start

    try:
        record_start(name, remote)
    except OSError as exc:  # the print has started; a missing log line only weakens a fallback count
        print(f"note: start not logged ({exc})")


def _cmd_upload(argv: list[str]) -> int:
    import shutil
    import tempfile
    from pathlib import Path

    (name, file), opts = _parse(argv, {"--as", "--secs"}, 2, "upload")
    original = _local(file)
    _ensure_thumbnails(original)
    # The bytes named by the hash are the bytes sent: hash and upload one snapshot, so a
    # slicer rewriting FILE meanwhile cannot store other content under this name.
    with tempfile.TemporaryDirectory(prefix="3d-upload-") as tmp:
        local = Path(tmp) / original.name
        shutil.copyfile(original, local)
        return _upload_snapshot(name, file, local, opts)


def _upload_snapshot(name: str, file: str, local: Path, opts: dict[str, str]) -> int:
    from printer_ops.base import PrinterRefused, safe_remote_name

    remote = safe_remote_name(local, opts.get("--as"))
    adapter = _adapter(name, opts, write=True)
    _glue_check(name, adapter, local)
    st = adapter.status()
    if st.busy and (not adapter.upload_while_busy or st.filename == remote):
        why = "it would overwrite the file being printed" if st.filename == remote else \
            f"the {adapter.kind} firmware does not protect a running job from file writes"
        raise PrinterRefused(
            f"{name} is {st.state} ({st.filename or 'no file'}); upload refused: {why}",
            command="printer", remediation=[f"Wait until it is idle: 3d printer status {name}"],
        )
    res = adapter.upload(local, remote)
    print(f"uploaded {res.name} to {name}: {res.size} B, size verified on the printer. NOT started.")
    if res.note:
        print(f"note: {res.note}")
    print(f"Start it with:  3d printer start {name} {file} --yes"
          + (f" --as {opts['--as']}" if "--as" in opts else ""))
    return 0


def _refuse_if_busy(name: str, st: PrinterStatus, when: str) -> None:
    from printer_ops.base import PrinterRefused

    if st.busy:
        raise PrinterRefused(
            f"{name} is {st.state} [{st.raw_state}]{' with ' + st.filename if st.filename else ''}; "
            f"start refused ({when})",
            command="printer",
            remediation=[f"Check: 3d printer status {name}", "A cancel is the owner's call (3d printer cancel --help); pause instead"],
        )


def _cmd_start(argv: list[str]) -> int:
    import shutil
    import tempfile
    from pathlib import Path

    (name, file), opts = _parse(argv, {"--yes", "--force", "--as", "--source-3mf", "--secs", "--bridge-max", "--no-bed-move",
                                 "--watch", "--colour-delta-e", "--fix-colour", "--fix-max-delta-e"}, 2,
                           "start")
    if "--yes" not in opts:
        raise UsageError(
            "start is a physical action and needs --yes",
            command="printer",
            remediation=[f"Confirm explicitly: 3d printer start {name} {file} --yes"],
        )
    original = _local(file)
    source = Path(opts["--source-3mf"]) if "--source-3mf" in opts else None
    if source is not None and not source.is_file():
        raise InputNotFound(str(source), command="printer")
    _ensure_thumbnails(original)
    # One immutable snapshot: the name hash, the read-back comparison and the preflight all see
    # the same bytes even if a slicer rewrites FILE meanwhile.
    with tempfile.TemporaryDirectory(prefix="3d-start-") as tmp:
        local = Path(tmp) / original.name
        shutil.copyfile(original, local)
        return _start_snapshot(name, file, original, local, source, opts)


def _require_stored_file(adapter: Adapter, name: str, file: str, remote: str, size: int,
                        opts: dict[str, str]) -> None:
    """Refuse unless the printer holds `remote` with exactly the local size."""
    from printer_ops.base import PrinterRefused

    stored = adapter.list_files(expect=(remote, size)).get(remote)
    if stored is None or stored.size != size:
        got = "absent" if stored is None else f"{stored.size} B"
        raise PrinterRefused(
            f"{remote} on {name} is {got}; local {file} is {size} B — start refused",
            command="printer", remediation=[f"Upload it first: 3d printer upload {name} {file}"
                                            + (f" --as {opts['--as']}" if "--as" in opts else "")],
        )


def _verify_remote_identity(adapter: Adapter, name: str, file: str, remote: str, local: Path) -> str:
    """Check the stored file is the local one; returns the local sha256."""
    from printer_ops.base import PrinterRefused, file_sha256

    # Identity of what will be printed with what is checked below: the read-back hash where
    # the firmware can return the file, else the hash in the name plus the size.
    remote_hash = adapter.remote_sha256(remote)
    local_hash = file_sha256(local)
    if remote_hash is not None and remote_hash != local_hash:
        raise PrinterRefused(
            f"{remote} on {name} has different content than {file} "
            f"(printer sha256 {remote_hash[:12]}…, local {local_hash[:12]}…) — start refused",
            command="printer", remediation=[f"Upload it again: 3d printer upload {name} {file}"],
        )
    identity = "read-back sha256 matches" if remote_hash else "content hash in the file name + size"
    print(f"remote file {remote}: {identity}")
    return local_hash


def _preflight_report(name: str, adapter: Adapter, st: PrinterStatus, original: Path, local: Path,
                      source: Path | None, opts: dict[str, str]) -> Any:
    """Run and print the preflight on the snapshot; the report is relabelled with the original path."""
    from printer_ops import bridge_max_for
    from printer_ops.colour_fix import DEFAULT_SLOT_DELTA_E, parse_delta_e
    from printer_ops.preflight import check_bed, run_preflight
    from printer_ops.printops_checks import context_from_options

    limits, limits_source = adapter.axis_limits()
    bridge, bridge_source = bridge_max_for(opts.get("--bridge-max"), adapter.device, command="printer")
    # the snapshot lives in a temp dir: NAME.3mf and NAME.slice-warnings.json sit next to the original

    # plus the PrintOps material gates of `3d print-preflight --printer NAME` (live 3d-api state
    # when configured, else fleet facts only)
    printops = context_from_options(name, axis_limits=None, api=None, offline=False, snapshot=None,
                                    command="printer")
    report = run_preflight(local, status=st, source_3mf=source, axis_limits=limits, limits_source=limits_source,
                           trusted_macros=adapter.trusted_macros, origin=original,
                           bridge_max=bridge, bridge_source=bridge_source, printops=printops,
                           colour_delta_e=parse_delta_e(opts.get("--colour-delta-e"), "--colour-delta-e",
                                                        DEFAULT_SLOT_DELTA_E, command="printer"),
                           bed=check_bed(adapter.device, move="--no-bed-move" not in opts) if adapter.device is not None
                           else None)
    report.file = f"{original} (snapshot)"
    print(report.render())
    return report


def _require_preflight_pass(report: Any, name: str, original: Path, local_hash: str, remote: str,
                            opts: dict[str, str]) -> None:
    """Refuse on a preflight FAIL unless --force is given and the owner approves it."""
    from printer_ops.base import PrinterRefused
    from printer_ops.preflight import FAIL

    if report.overall != FAIL:
        return
    if "--force" not in opts:
        raise PrinterRefused("preflight FAIL; start refused", command="printer",
                             remediation=["Fix the cause of each FAIL line above (a gate's false positive is a bug: "
                                          "file an issue and fix it).",
                                          "Forcing needs a one-time Telegram approval, not a flag: see --force in "
                                          "`3d printer --help`."])
    from printer_ops.force_hatch import require_force_approval

    forced = ", ".join(c.name for c in report.checks if c.status == FAIL)
    approval = require_force_approval(printer=name, file=str(original), sha256=local_hash, checks=report.checks,
                                      remote_name=remote)
    print(f"FORCED: starting despite preflight FAIL ({forced}); owner approved on Telegram ({approval})")


def _start_and_report(adapter: Adapter, name: str, remote: str) -> None:
    """Send the start and print the state after it; any unreadable outcome is reported as UNKNOWN."""
    from printer_ops.base import UNKNOWN, PrinterCommError
    from printer_ops.render import render_status

    _refuse_if_busy(name, adapter.status(), "state changed during preflight")
    dont_resend = [f"Do NOT resend blindly. Check: 3d printer status {name}"]
    try:
        adapter.start(remote)
    except PrinterCommError as exc:
        raise PrinterCommError(
            f"start request for {remote} on {name} failed: outcome UNKNOWN ({exc.message})",
            command="printer", remediation=dont_resend,
        ) from exc
    print(f"start acknowledged by {name}: {remote}")
    _log_start(name, remote)
    try:
        after = adapter.status()
    except PrinterCommError as exc:
        raise PrinterCommError(
            f"start of {remote} on {name} was acknowledged, but the state after it is unreadable: "
            f"outcome UNKNOWN ({exc.message})",
            command="printer", remediation=dont_resend,
        ) from exc
    if after.state == UNKNOWN:
        raise PrinterCommError(
            f"start of {remote} on {name} was acknowledged, but the printer's state is unknown "
            f"[{after.raw_state}]: outcome UNKNOWN",
            command="printer", remediation=dont_resend,
        )
    print(render_status(name, adapter, after))


def _fix_colour_and_upload(name: str, original: Path, local: Path, source: Path | None, st: PrinterStatus,
                           adapter: Adapter, opts: dict[str, str]) -> None:
    """start --fix-colour: rewrite ORIGINAL (and its project 3MF) to the colours the printer reports,
    refresh the snapshot LOCAL from it and upload it: its hash, so its stored name, changed."""
    import shutil

    from printer_ops.base import safe_remote_name
    from printer_ops.colour_fix import DEFAULT_FIX_MAX_DELTA_E, fix_to_loaded, parse_delta_e

    limit = parse_delta_e(opts.get("--fix-max-delta-e"), "--fix-max-delta-e", DEFAULT_FIX_MAX_DELTA_E,
                          command="printer")
    fixed = fix_to_loaded(original, st, source, limit, command="printer")
    if fixed is None:
        print("--fix-colour: the loaded colours already equal the G-code's; nothing rewritten")
        return
    print("\n".join(fixed.lines()))
    shutil.copyfile(original, local)
    res = adapter.upload(local, safe_remote_name(local, opts.get("--as")))
    print(f"uploaded the colour-fixed file to {name} as {res.name}: {res.size} B, size verified on the printer")


def _after_start(name: str, original: Path, opts: dict[str, str]) -> None:
    """The job watch: launched with --watch, else the command to run is printed."""
    from printer_ops.jobwatch_launch import after_start

    after_start(name, original, watch="--watch" in opts)


def _start_snapshot(name: str, file: str, original: Path, local: Path, source: Path | None,
                    opts: dict[str, str]) -> int:
    from printer_ops.base import safe_remote_name

    safe_remote_name(local, opts.get("--as"))  # a name the printer would refuse fails before anything is written
    adapter = _adapter(name, opts, write=True)
    _glue_check(name, adapter, local)

    st = adapter.status()
    _refuse_if_busy(name, st, "before preflight")
    from printer_ops.plate_care import require_bed_leveling
    require_bed_leveling(name, adapter)
    if "--fix-colour" in opts:
        _fix_colour_and_upload(name, original, local, source, st, adapter, opts)
    remote = safe_remote_name(local, opts.get("--as"))  # content-addressed: <stem>-<sha256[:16]>.gcode
    size = local.stat().st_size
    _require_stored_file(adapter, name, file, remote, size, opts)
    local_hash = _verify_remote_identity(adapter, name, file, remote, local)
    report = _preflight_report(name, adapter, st, original, local, source, opts)
    _require_preflight_pass(report, name, original, local_hash, remote, opts)
    _start_and_report(adapter, name, remote)
    _after_start(name, original, opts)
    return 0


_SLOT_PASS_THROUGH = {"--brand": "--vendor", "--colour": "--color"}  # `slot set` spellings -> `printers filament set`


def _cmd_slot(argv: list[str]) -> int:
    """`slot set NAME T<n> --material M --color #RRGGBB [--brand B]` and `slot show NAME`: the head
    filament record of the printer, through `3d printers filament` (ONE implementation of the write:
    Adapter.set_head_filament, read back; refusals for non-`full` access, a running job, official RFID)."""
    import re

    from printers_cli.filament import run as filament

    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 1
    action, rest = argv[0], argv[1:]
    if action == "show":
        return filament(["show", *rest])
    if action != "set":
        raise UsageError(f"unknown slot action {action!r}; accepted: set, show", command="printer",
                         remediation=["3d printer slot set NAME T<n> --material PETG --color '#RRGGBB'"])
    if len(rest) < 2 or rest[0].startswith("-") or rest[1].startswith("-"):
        raise UsageError("slot set needs the printer and the head: slot set NAME T<n> --material M --color #RRGGBB",
                         command="printer", remediation=["3d printer slot set u1 T3 --material PETG --color '#FEE5A5'"])
    name, head, options = rest[0], rest[1], rest[2:]
    if not re.fullmatch(r"[Tt][0-9]+", head):
        raise UsageError(f"{head!r} is not a head label: T<n> as the printer shows it (U1: T1..T4)", command="printer")
    return filament(["set", f"{name}/{head.upper()}", *(_SLOT_PASS_THROUGH.get(o, o) for o in options)])


def _cmd_cancel(argv: list[str]) -> int:
    """`cancel NAME --yes --confirm-printer NAME --confirm-job FILE`: the owner's cancel, the one door to a print
    cancel (printer_ops/cancel_guard.py). `--yes` and the typed names prove the exact printer and job were read;
    they are not approval: the owner's fresh explicit consent is, and an agent never runs this without it (#789)."""
    from printer_ops.base import ACTIVE_JOB_STATES, PrinterRefused
    from printer_ops.cancel_guard import confirm_owner_cancel, native_job_id
    from printer_ops.render import render_status

    (name,), opts = _parse(argv, {"--yes", "--secs", "--confirm-printer", "--confirm-job"}, 1, "cancel")
    if "--yes" not in opts:
        raise UsageError("cancel stops a physical job and needs --yes", command="printer",
                         remediation=[f"Only with the owner's fresh explicit consent: 3d printer cancel {name} --yes "
                                      f"--confirm-printer {name} --confirm-job FILE.gcode"])
    adapter = _adapter(name, opts, write=True)  # a read-only printer says so before anything about consent
    if "--confirm-printer" not in opts or "--confirm-job" not in opts:
        raise UsageError("cancel needs the owner's fresh explicit consent for the exact printer and job: "
                         "--confirm-printer NAME and --confirm-job FILE.gcode, typed (`--yes` alone is not consent)",
                         command="printer",
                         remediation=["Monitoring and agents only PAUSE a print: 3d printer -n NAME pause",
                                      f"Owner agreed? 3d printer cancel {name} --yes --confirm-printer {name} "
                                      "--confirm-job FILE.gcode"])
    st = adapter.status()
    if st.state not in ACTIVE_JOB_STATES:
        raise PrinterRefused(f"{name} is {st.state} [{st.raw_state}]: no job to cancel", command="printer")
    consent = confirm_owner_cancel(name, st.filename, opts["--confirm-printer"], opts["--confirm-job"],
                                   native_job_id(adapter, st.filename))
    adapter.cancel(consent)
    print(f"cancel sent to {name} (job {st.filename or '?'})")
    print(render_status(name, adapter, adapter.status()))
    return 0


# Everything vision_detect.py imports: outside the repo's .venv, `uv run --with` gets only these
# (no project deps), and printer-devices.yaml (pyyaml) and the camera geometry (scipy) need theirs.
VISION_DEPS = "numpy,opencv-python-headless,onnxruntime,pyyaml,scipy"


def _cmd_vision(argv: list[str]) -> int:
    """`vision NAME ...` is shorthand for `vision run NAME ...`; eval/record/fetch-model pass
    through."""
    if argv and argv[0] == "doctor":  # stdlib-only: never starts the vision toolchain
        from printer_ops.deploy_check import run as doctor

        return doctor(argv[1:])
    if argv and argv[0] not in ("eval", "record", "fetch-model", "fit-head", "run", "-h", "--help"):
        argv = ["run", *argv]
    from cli.pyrun import exec_tool

    return exec_tool(VISION_DEPS, "vision_detect.py", argv)


def _cmd_bed(argv: list[str]) -> int:
    from cli.pyrun import exec_tool
    from printer_ops.bed import BED_DEPS, BED_TOOL

    if argv and argv[0] == "inspect":
        return exec_tool(BED_DEPS, "bed_inspect.py", argv[1:])
    return exec_tool(BED_DEPS, BED_TOOL, argv)


def _run_evidence(rest: list[str], name: str | None) -> int:
    from printer_ops.evidence import run as evidence

    return evidence(rest)


def _run_watch(rest: list[str], name: str | None) -> int:
    if "--job" in rest:
        from printer_ops.jobwatch_run import run as jobwatch

        return jobwatch(rest)
    from printer_ops.watch_run import run as watch

    return watch(rest)


def _run_supervise(rest: list[str], name: str | None) -> int:
    from printer_ops.supervise import run as supervise

    return supervise(rest)


def _run_ondemand(rest: list[str], name: str | None) -> int:
    from printer_ops.ondemand import main as ondemand

    return ondemand(rest)


def _run_guard(rest: list[str], name: str | None) -> int:
    from printer_ops.guard import run as guard

    return guard(rest, vision_deps=VISION_DEPS)


def _run_agent(rest: list[str], name: str | None) -> int:
    from printer_ops.printer_agent import run as agent

    return agent(rest)


def _run_doctor(rest: list[str], name: str | None) -> int:
    from printers_cli import dispatch

    return dispatch(["doctor", *rest])


def _run_todo(rest: list[str], name: str | None) -> int:
    from printops.todo_cli import run as todo

    return todo(rest, printer=name)


def _run_macro(rest: list[str], name: str | None) -> int:
    from printer_ops.macro_cli import run_macro

    return run_macro(name, rest)


def _run_aliases(rest: list[str], name: str | None) -> int:
    from printer_ops.alias_cli import run_aliases

    return run_aliases(name, rest)


def _run_alias(sub: str, rest: list[str], name: str | None) -> int:
    """A subcommand that is none of the above: an alias of printer NAME (home, load, ...), else unknown."""
    from printer_ops.alias_cli import run_alias

    aliased = run_alias(name, sub, rest)
    if aliased is not None:
        return aliased
    raise UsageError(f"unknown subcommand '{sub}'", command="printer",
                     remediation=["Use list, status, upload, start, slot, cancel, evidence, watch, supervise, ondemand, vision, guard, bed, subscribe, unsubscribe, "
                                  "subscriptions, agent, doctor, todo (issues), macro, aliases or an alias (home, level, load, ...) — see `3d printer --help`."])


def _run_subscriptions(sub: str) -> Callable[[list[str], str | None], int]:
    """Handler for subscribe/unsubscribe/subscriptions: the module takes the subcommand word too."""
    def handler(rest: list[str], name: str | None) -> int:
        from printer_ops.subscriptions import run as subscriptions

        return subscriptions(sub, rest)
    return handler


# subcommand -> handler(rest, -n/--name value). Add new subcommands here.
_SUBCOMMANDS: dict[str, Callable[[list[str], str | None], int]] = {
    "list": lambda rest, name: _cmd_list(rest),
    "status": lambda rest, name: _cmd_status(rest),
    "upload": lambda rest, name: _cmd_upload(rest),
    "start": lambda rest, name: _cmd_start(rest),
    "slot": lambda rest, name: _cmd_slot(rest),
    "cancel": lambda rest, name: _cmd_cancel(rest),
    "evidence": _run_evidence,
    "watch": _run_watch,
    "supervise": _run_supervise,
    "ondemand": _run_ondemand,
    "vision": lambda rest, name: _cmd_vision(rest),
    "guard": _run_guard,
    "bed": lambda rest, name: _cmd_bed(rest),
    "subscribe": _run_subscriptions("subscribe"),
    "unsubscribe": _run_subscriptions("unsubscribe"),
    "subscriptions": _run_subscriptions("subscriptions"),
    "agent": _run_agent,
    "doctor": _run_doctor,
    "todo": _run_todo,
    "issues": _run_todo,
    "macro": _run_macro,
    "aliases": _run_aliases,
}


def run(argv: list[str]) -> int:
    if not argv:
        print(USAGE)
        return 1
    name, argv = _printer_name(argv)
    if not argv:
        print(USAGE)
        return 1
    sub, rest = argv[0], argv[1:]
    if sub in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    if name is not None and sub in _NAME_AS_POSITIONAL:
        raise UsageError(f"-n/--name selects the printer for `todo`/`issues`, `macro`, `aliases` and the aliases; `{sub}` takes the printer as NAME",
                         command="printer", remediation=[f"3d printer {sub} {name} …"])
    handler = _SUBCOMMANDS.get(sub)
    if handler is None:
        return _run_alias(sub, rest, name)
    return handler(rest, name)


def _printer_name(argv: list[str]) -> tuple[str | None, list[str]]:
    """A leading `-n NAME` / `--name NAME` / `--name=NAME`: the printer, by its fleet name."""
    if argv and argv[0].startswith("--name="):
        name = argv[0].split("=", 1)[1]
        if not name:
            raise UsageError("--name= needs the printer name, e.g. `3d printer --name=u1 issues list`",
                             command="printer")
        return name, argv[1:]
    if argv and argv[0] in ("-n", "--name"):
        if len(argv) < 2 or argv[1].startswith("-"):
            raise UsageError(f"{argv[0]} needs the printer name, e.g. `3d printer -n u1 issues list`",
                             command="printer")
        return argv[1], argv[2:]
    return None, argv


COMMAND = Command(
    name="printer",
    group="SLICING",
    summary="drive configured printers: list / status / upload / start --yes / slot set / cancel (owner only) / evidence / watch / vision / subscribe / agent / todo",
    usage=USAGE,
    run=run,
)
