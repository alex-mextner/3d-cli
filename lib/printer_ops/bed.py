"""bed.py — the stdlib half of the printer bed state (issue #303): config, state file, events,
the start gate, the optional clear acknowledgement and the `3d printer watch` child process.

WHAT: the camera can tell whether the bed is clear (the parts were taken off) and whether the
  removable build plate is on it; the pixel work is lib/bed_state.py (numpy + OpenCV, run
  through cli.pyrun). This module holds everything that must stay importable without them:
  * `BedConfig`   the `watch.bed:` block of a printer (fleet/printers.yaml or
                  printer-devices.yaml), validated;
  * paths         references in <data dir>/bed/<printer>/, the last verdict in
                  <state dir>/bed/<printer>.json, evidence frames in <cache dir>/vision/bed/;
  * `BedChild`    `3d printer watch` runs `bed_state.py monitor NAME` per printer with
                  `watch.bed.enabled: true` and turns its JSON lines into watch Events
                  (bed_clear, bed_occupied, plate_present, plate_missing: info; bed_unknown,
                  the camera cannot tell right after a job: warning, so it reaches a person);
  * the gate     preflight.check_bed, the `bed` line of `3d printer start` / `3d print-preflight --printer`:
                  FAIL on objects or a missing plate, PASS on a clear bed with the plate,
                  WARN when the camera cannot tell;
  * `clear_ack`   optional `watch.bed.clear_ack`: one short motor sound after bed_clear so the
                  person at the printer hears that the camera saw the clear bed.

WRITES: three, all guarded by the printer reading idle/complete/cancelled just before the write (the light,
  while a job prints, only for the job watch's frame).
  `clear_ack` is the first: one G-code line that the printer's `trusted_macros` lists, at most once
  per bed_clear event and per debounce window, never below `min_z_mm` (a Z buzz must not reach the
  nozzle). The second is the auto view (lib/bed_view.py, `watch.bed.auto_view`): a Z-only move of
  the bed to where the camera sees the whole plate and back, only from `3d printer bed status`
  and the checks built on it (preflight `bed`, the one-shot `bed-free` subscription); the watch
  monitor never moves anything. The third is the printer's light (printer_ops/bed_light.py,
  `watch.bed.light`): switched on before a camera frame of those checks, a reference capture and the
  job watch's frame, and back off after it; the watch monitor only reads idle frames and never
  touches it. Everything else only reads (camera snapshot, print_stats, toolhead).

INVARIANTS: stdlib only at import time; numpy/OpenCV live in bed_state.py.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from errors import InvalidArgument
from printer_ops.bed_light import BUILTIN_LIGHT_COMMANDS, LIGHT_KINDS, LightConfig

if TYPE_CHECKING:
    from printer_ops.devices import Device
    from printer_ops.watch import Event

# What bed_state.py imports (numpy/OpenCV for pixels, scipy+pyyaml for the camera calibration
# and printer-devices.yaml) when it runs outside the repo .venv.
BED_DEPS = "numpy,opencv-python-headless,pyyaml,scipy"
BED_TOOL = "bed_state.py"

CLEAR, OCCUPIED, PRINTING, UNKNOWN = "clear", "occupied", "printing", "unknown"
PRESENT, MISSING = "present", "missing"
KINDS = ("bed_clear", "bed_occupied", "plate_present", "plate_missing", "bed_unknown")
# Printer states in which the bed may be judged and acknowledged (base.py normalized states).
QUIET_STATES = ("idle", "complete", "cancelled")

# Auto view (the bed is moved in Z to where the camera sees the whole plate; lib/bed_view.py).
# `watch.bed.auto_view` is off unless a printer's entry turns it on (fleet/printers.yaml sets it for
# the U1, the printer whose Z axis is the bed and whose camera calibration is bundled).
AUTO_VIEW_MIN = 0.85          # share of the plate that must be in the frame for the bed to be judged
AUTO_VIEW_FEED = 600          # mm/min of the Z-only move (10 mm/s)
AUTO_VIEW_Z_FLOOR = 10.0      # the bed is never raised closer to the nozzles than this (the post-G28 rest Z)
AUTO_VIEW_Z_TOP_MARGIN = 5.0  # ... nor lowered to within this of stepper_z.position_max (resume.z_max_mm)
AUTO_VIEW_CLEARANCE = 15.0    # mm between the tallest thing that may stand on the bed and the nozzles
AUTO_VIEW_SETTLE_S = 8.0      # after the move: the camera's own frame rewrite (~4 s) plus vibration
BED_VIEW_EVENT = "bed_free"   # the event of the one-shot `3d printer subscribe --once --on bed-free`

BED_KEYS = ("enabled", "interval_s", "roi", "plate_mask", "volume_height_mm", "z_tol_mm", "stale_s", "clear_ack",
            "thresholds", "auto_view", "auto_view_min", "auto_view_part_mm", "light", "plate", "reference_max_age_days",
            "auto_reference", "views", "camera", "reference_park_xy")

# The per-printer overrides of bed_state.Thresholds (tuned on the U1 and K1 SE frames of tests/data/bed;
# another camera may need other values): every field of that dataclass, a test keeps the two in step.
THRESHOLD_KEYS = ("level", "detrend_px", "edge_px", "clear_blob_px", "clear_max", "occupied_blob_px", "occupied_min",
                  "plate_missing_min", "plate_tie", "surface_min", "change_min", "settle_frames", "match_px", "view_min",
                  "shift_px", "open_px", "low_view", "occupied_blob_low_px", "light_norm")
ACK_KEYS = ("enabled", "command", "debounce_minutes", "min_z_mm")
LIGHT_KEYS = ("enabled", "object", "on_gcode", "off_gcode", "settle_s")


def _log(msg: str) -> None:
    print(f"bed: {msg}", file=sys.stderr, flush=True)


# ---- config ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class AckConfig:
    command: tuple[str, ...]  # G-code lines sent as one script; each first word is in trusted_macros
    debounce_s: float = 600.0
    min_z_mm: float = 10.0  # no ack while the bed is closer than this to the nozzle


@dataclass(frozen=True)
class BedConfig:
    enabled: bool = False
    interval_s: float = 1.0               # camera + state poll while the printer is quiet
    roi: tuple[tuple[float, float], ...] | None = None  # bed polygon (0..1) at the reference Z
    volume_height_mm: float = 80.0        # calibrated cameras: judge the bed up to this height
    z_tol_mm: float = 0.5                 # no camera calibration (roi): a reference is used only within this Z distance
    stale_s: float = 120.0                # the gate re-checks when the last verdict is older
    clear_ack: AckConfig | None = None
    thresholds: tuple[tuple[str, float], ...] = ()  # overrides of bed_state.Thresholds fields (THRESHOLD_KEYS)
    auto_view: bool = False               # move the bed in Z to where the camera sees the whole plate (bed_view.py)
    auto_view_min: float = AUTO_VIEW_MIN  # share of the plate in the frame below which the bed is moved
    auto_view_part_mm: float | None = None  # declared height of the tallest thing that may stand on the bed
    light: LightConfig = LightConfig()    # the printer's light for every camera frame (bed_light.py)
    plate: str = "default"                # the plate type in use: references are kept per plate type (bed_refs.py)
    reference_max_age_days: float = 30.0  # an older reference never makes a verdict `occupied`
    auto_reference: bool = False          # refresh the reference after a confident clear check (bed_refresh.py)
    views: tuple[tuple[float, float], ...] = ()  # (toolhead Z, share of the plate in the frame): the owner's override
    reference_park_xy: tuple[float, float] | None = None  # visually verified head-away pose; no guessed default
    camera: str | None = None             # snapshot URL of the bed camera (else watch.vision.camera / the model's)


def _num(value: Any, what: str, minimum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or value < minimum:
        raise InvalidArgument(what, str(value), [f"a number >= {minimum:g}"], command="printer")
    return float(value)


def _flag(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise InvalidArgument(what, str(value), ["true", "false"], command="printer")
    return value


def _fraction(value: Any, what: str) -> float:
    n = _num(value, what, 0.0)
    if not 0.0 < n <= 1.0:
        raise InvalidArgument(what, str(value), ["a share of the plate in the frame, above 0 and at most 1"],
                              command="printer")
    return n


def _thresholds(value: Any, what: str) -> tuple[tuple[str, float], ...]:
    if not isinstance(value, dict):
        raise InvalidArgument(what, str(value), [f"a mapping of {', '.join(THRESHOLD_KEYS)} to numbers"], command="printer")
    unknown = sorted(set(value) - set(THRESHOLD_KEYS))
    if unknown:
        raise InvalidArgument(what, ", ".join(unknown), THRESHOLD_KEYS, command="printer")
    return tuple((k, _num(v, f"{what}.{k}", 0)) for k, v in value.items())


def _roi(value: Any, what: str) -> tuple[tuple[float, float], ...]:
    ok = (isinstance(value, list) and len(value) >= 3
          and all(isinstance(p, list) and len(p) == 2
                  and all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0.0 <= v <= 1.0 for v in p)
                  for p in value))
    if not ok:
        raise InvalidArgument(what, str(value), ["a polygon of >= 3 [x, y] points, x and y in 0..1 of the frame"],
                              command="printer")
    return tuple((float(x), float(y)) for x, y in value)


def _roi_config(raw: dict[str, Any], where: str) -> tuple[tuple[float, float], ...] | None:
    """`roi`, or its alias `plate_mask`: the plate polygon (0..1 of the frame) at the reference Z."""
    if "roi" in raw and "plate_mask" in raw:
        raise InvalidArgument(f"{where}.plate_mask", "given with roi", ["only one of roi and plate_mask: the same polygon"],
                              command="printer")
    key = "roi" if "roi" in raw else "plate_mask"
    return _roi(raw[key], f"{where}.{key}") if key in raw else None


def _views(value: Any, what: str) -> tuple[tuple[float, float], ...]:
    """`views: {Z: share of the plate in the frame}`, sorted by Z."""
    if not isinstance(value, dict) or not value:
        raise InvalidArgument(what, str(value), ["a mapping of toolhead Z (mm) to the share of the plate in the frame "
                                                 "there (0..1), e.g. {70: 1.0, 200: 0.15}"], command="printer")
    out = []
    for key, share in value.items():
        z = _num(key if not isinstance(key, str) else _number_text(key, what), f"{what} Z", 0)
        frac = _num(share, f"{what}[{key}]", 0)
        if frac > 1:
            raise InvalidArgument(f"{what}[{key}]", str(share), ["a share of the plate in the frame, 0..1"],
                                  command="printer")
        out.append((z, frac))
    return tuple(sorted(out))


def _number_text(text: str, what: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise InvalidArgument(what, text, ["a number of mm as the key"], command="printer") from None


def _camera_url(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ch in value for ch in " \n\r\t"):
        raise InvalidArgument(what, str(value), ["a snapshot URL (http://HOST:PORT/?action=snapshot) or a path on the "
                                                 "printer's Moonraker"], command="printer")
    return value.strip()


def _view_config(raw: dict[str, Any], where: str) -> dict[str, Any]:
    """The keys of `watch.bed` about what the camera sees: the Z views and the camera URL."""
    return {"views": _views(raw["views"], f"{where}.views") if "views" in raw else (),
            "camera": _camera_url(raw["camera"], f"{where}.camera") if "camera" in raw else None}


def _ack_lines(raw: Any, where: str, device: Device) -> list[str]:
    lines = [raw] if isinstance(raw, str) else raw
    if (not isinstance(lines, list) or not lines
            or not all(isinstance(c, str) and c.strip() and not any(ch in c for ch in "\n\r;") for c in lines)):
        raise InvalidArgument(f"{where}.command", str(raw),
                              ["one G-code line (STEPPER_BUZZ STEPPER=stepper_z) or a list of lines, no comments"],
                              command="printer", extra=f"Fix {device.source}.")
    for line in lines:
        word = line.split()[0].upper()
        if word in ("STEPPER_BUZZ", "FORCE_MOVE") and not re.search(r"\bSTEPPER=stepper_z\d*\b", line, re.IGNORECASE):
            raise InvalidArgument(f"{where}.command", line, [f"{word} STEPPER=stepper_z (a Z stepper)"],
                                  command="printer", extra="min_z_mm guards the bed only: buzz a Z stepper.")
        if word not in device.trusted_macros:
            raise InvalidArgument(f"{where}.command", line, [f"a command listed in {device.name}.trusted_macros"],
                                  command="printer",
                                  extra=f"Add {word} to {device.name}.trusted_macros in {device.source} first "
                                        "(it is the list of commands 3d may let the printer run).")
    return lines


def _ack(value: Any, device: Device) -> AckConfig | None:
    where = f"{device.name}.watch.bed.clear_ack"
    if not isinstance(value, dict):
        raise InvalidArgument(where, str(value), ["a mapping: {enabled, command, debounce_minutes, min_z_mm}"],
                              command="printer", extra=f"Fix {device.source}.")
    unknown = sorted(set(value) - set(ACK_KEYS))
    if unknown:
        raise InvalidArgument(where, ", ".join(unknown), ACK_KEYS, command="printer", extra=f"Fix {device.source}.")
    if not _flag(value.get("enabled", False), f"{where}.enabled"):
        return None
    lines = _ack_lines(value.get("command"), where, device)
    return AckConfig(tuple(c.strip() for c in lines),
                     _num(value.get("debounce_minutes", 10), f"{where}.debounce_minutes", 0) * 60,
                     _num(value.get("min_z_mm", 10), f"{where}.min_z_mm", 0))


def _light_object(value: Any, where: str, device: Device) -> str:
    parts = value.split() if isinstance(value, str) else []
    if len(parts) != 2 or parts[0] not in LIGHT_KINDS:
        raise InvalidArgument(f"{where}.object", str(value), [f"{kind} NAME" for kind in LIGHT_KINDS],
                              command="printer", extra=f"Name the light as Moonraker lists it. Fix {device.source}.")
    return " ".join(parts)


def _light_lines(raw: Any, where: str, device: Device) -> tuple[str, ...]:
    lines = [raw] if isinstance(raw, str) else raw
    if (not isinstance(lines, list) or not lines
            or not all(isinstance(c, str) and c.strip() and not any(ch in c for ch in "\n\r;") for c in lines)):
        raise InvalidArgument(where, str(raw), ["one G-code line (LIGHT_ON) or a list of lines, no comments"],
                              command="printer", extra=f"Fix {device.source}.")
    for line in lines:
        word = line.split()[0].upper()
        if word not in BUILTIN_LIGHT_COMMANDS and word not in device.trusted_macros:
            raise InvalidArgument(where, line, [f"SET_LED, SET_PIN or a command listed in {device.name}.trusted_macros"],
                                  command="printer",
                                  extra=f"Add {word} to {device.name}.trusted_macros in {device.source} first "
                                        "(it is the list of commands 3d may let the printer run).")
    return tuple(c.strip() for c in lines)


def _light(value: Any, device: Device) -> LightConfig:
    where = f"{device.name}.watch.bed.light"
    if not isinstance(value, dict):
        raise InvalidArgument(where, str(value), ["a mapping: {object, on_gcode, off_gcode, settle_s, enabled}"],
                              command="printer", extra=f"Fix {device.source}.")
    unknown = sorted(set(value) - set(LIGHT_KEYS))
    if unknown:
        raise InvalidArgument(where, ", ".join(unknown), LIGHT_KEYS, command="printer", extra=f"Fix {device.source}.")
    return LightConfig(
        enabled=_flag(value.get("enabled", True), f"{where}.enabled"),
        object=_light_object(value["object"], where, device) if "object" in value else None,
        on_gcode=_light_lines(value["on_gcode"], f"{where}.on_gcode", device) if "on_gcode" in value else (),
        off_gcode=_light_lines(value["off_gcode"], f"{where}.off_gcode", device) if "off_gcode" in value else (),
        settle_s=_num(value.get("settle_s", LightConfig.settle_s), f"{where}.settle_s", 0))


def _plate(value: Any, what: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", value):
        raise InvalidArgument(what, str(value), ["a name of letters, digits, `_`, `-` or `.` (at most 40), e.g. textured"],
                              command="printer")
    return value


def _reference_config(raw: dict[str, Any], where: str) -> dict[str, Any]:
    """The keys of `watch.bed` about the references: plate type, age limit, the automatic refresh."""
    return {"plate": _plate(raw.get("plate", "default"), f"{where}.plate"),
            "reference_max_age_days": _num(raw.get("reference_max_age_days", 30.0),
                                           f"{where}.reference_max_age_days", 0),
            "auto_reference": _flag(raw.get("auto_reference", False), f"{where}.auto_reference")}


def bed_config(device: Device) -> BedConfig:
    """`watch.bed` of a device, validated (absent = monitor off)."""
    raw = (device.watch or {}).get("bed")
    if raw is None:
        return BedConfig()
    where = f"{device.name}.watch.bed"
    if not isinstance(raw, dict):
        raise InvalidArgument(where, str(raw), ["a mapping, e.g. {enabled: true}"], command="printer",
                              extra=f"Fix {device.source}.")
    unknown = sorted(set(raw) - set(BED_KEYS))
    if unknown:
        raise InvalidArgument(where, ", ".join(unknown), BED_KEYS, command="printer", extra=f"Fix {device.source}.")
    from printer_ops.reference_conditions import parse_park

    cfg = BedConfig(
        reference_park_xy=parse_park(raw.get("reference_park_xy")),
        enabled=_flag(raw.get("enabled", False), f"{where}.enabled"),
        interval_s=_num(raw.get("interval_s", 1.0), f"{where}.interval_s", 0.2),
        roi=_roi_config(raw, where),
        volume_height_mm=_num(raw.get("volume_height_mm", 80.0), f"{where}.volume_height_mm", 0),
        z_tol_mm=_num(raw.get("z_tol_mm", 0.5), f"{where}.z_tol_mm", 0),
        stale_s=_num(raw.get("stale_s", 120.0), f"{where}.stale_s", 1),
        clear_ack=_ack(raw["clear_ack"], device) if "clear_ack" in raw else None,
        thresholds=_thresholds(raw["thresholds"], f"{where}.thresholds") if "thresholds" in raw else (),
        auto_view=_flag(raw.get("auto_view", False), f"{where}.auto_view"),
        auto_view_min=_fraction(raw.get("auto_view_min", AUTO_VIEW_MIN), f"{where}.auto_view_min"),
        auto_view_part_mm=_num(raw["auto_view_part_mm"], f"{where}.auto_view_part_mm", 0)
        if "auto_view_part_mm" in raw else None,
        light=_light(raw["light"], device) if "light" in raw else LightConfig(),
        **_reference_config(raw, where),
        **_view_config(raw, where),
    )
    if cfg.enabled and cfg.camera is None:
        from printer_ops.camera import camera_spec

        spec = camera_spec(device)
        if not spec.present:  # the monitor would fail on its first frame: say so when the config is read
            raise InvalidArgument(f"{where}.enabled", "true", ["a printer with a camera (watch.vision.camera)"],
                                  command="printer", extra=f"{device.name} has no camera ({spec.source}); fix {device.source}.")
    return cfg


# ---- files ----------------------------------------------------------------------------------

def refs_dir(printer: str) -> Path:
    """Reference frames of the empty bed (user-captured, not regenerable: data dir)."""
    from cli.paths import data_dir

    return data_dir() / "bed" / printer


def state_path(printer: str) -> Path:
    from cli.paths import state_dir

    return state_dir() / "bed" / f"{printer}.json"


def evidence_dir() -> Path:
    from cli.paths import cache_dir

    return cache_dir() / "vision" / "bed"


@dataclass(frozen=True)
class Calibration:
    """What `3d printer bed calibrate NAME` learnt (calibration.json next to the references)."""

    views: tuple[tuple[float, float], ...]  # (toolhead Z, share of the plate in the frame), by Z
    plate_mask: tuple[tuple[float, float], ...] | None  # the plate polygon (0..1 of the frame) where most of it shows
    ts: float
    method: str


def calibration_path(printer: str) -> Path:
    return refs_dir(printer) / "calibration.json"


def read_calibration(printer: str) -> Calibration | None:
    """The learnt Z views of `printer`, or None (never calibrated, or the file is unusable: logged)."""
    path = calibration_path(printer)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        views = tuple(sorted((float(z), float(f)) for z, f in doc["views"]))
        if len(views) < 2 or not all(math.isfinite(z) and math.isfinite(f) and 0.0 <= f <= 1.0 for z, f in views):
            raise ValueError("needs at least two finite Z views with a share of 0..1")
        mask = doc.get("plate_mask")
        return Calibration(views, None if not mask else tuple((float(x), float(y)) for x, y in mask),
                           float(doc.get("ts", 0)), str(doc.get("method", "")))
    except OSError:
        return None
    except (ValueError, KeyError, TypeError) as exc:
        _log(f"ignoring {path}: {exc}")
        return None


def write_calibration(printer: str, doc: dict[str, Any]) -> Path:
    path = calibration_path(printer)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)
    return path


def read_state(printer: str) -> dict[str, Any] | None:
    try:
        data = json.loads(state_path(printer).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_state(printer: str, data: dict[str, Any]) -> None:
    path = state_path(printer)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)


# ---- events ---------------------------------------------------------------------------------

def transitions(prev_bed: str | None, prev_plate: str | None, bed: str, plate: str) -> list[str]:
    """Event kinds for a new verdict. Unknown never forgets the last known value and fires only
    as bed_unknown on the first verdict after a job (the bed was "printing"): never silence
    after a job. plate_present fires only after plate_missing (not after every job)."""
    kinds = []
    if bed in (CLEAR, OCCUPIED) and bed != prev_bed:
        kinds.append(f"bed_{bed}")
    elif bed == UNKNOWN and prev_bed == PRINTING:
        kinds.append("bed_unknown")
    if plate == MISSING and prev_plate != MISSING:
        kinds.append("plate_missing")
    elif plate == PRESENT and prev_plate == MISSING:
        kinds.append("plate_present")
    return kinds


def event_from(printer: str, obj: dict[str, Any]) -> Event:
    """A monitor JSON `event` object -> watch Event (unknown kinds are refused; bed_unknown is a
    warning, the rest info)."""
    from printer_ops.watch import INFO, WARNING, Event

    kind = str(obj.get("kind", ""))
    if kind not in KINDS:
        raise ValueError(f"unknown bed event kind {kind!r}")
    raw = obj.get("data")
    data: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    ts = obj.get("ts")
    return Event(printer, kind, WARNING if kind == "bed_unknown" else INFO, str(obj.get("text") or kind), data,
                 key=str(obj.get("key") or f"{printer}:{kind}"),
                 ts=float(ts) if isinstance(ts, (int, float)) else time.time())


# ---- watch child ----------------------------------------------------------------------------

def monitor_argv(printer: str) -> list[str]:
    from cli.pyrun import tool_argv

    return tool_argv(BED_DEPS, BED_TOOL, ["monitor", printer])


class BedChild:
    """`bed_state.py monitor NAME` as a child of `3d printer watch`: its stdout JSON lines
    become Events (`{"event": {...}}`) and heartbeat fields (`{"state": {...}}`); stderr goes
    to the watcher's stderr (the journal). A crash restarts it with backoff 10 s .. 5 min."""

    def __init__(self, printer: str, submit: Callable[[Event], None], stop: threading.Event,
                 on_state: Callable[[str, dict[str, Any]], None] | None = None,
                 argv: Callable[[str], list[str]] = monitor_argv) -> None:
        self.printer = printer
        self.submit = submit
        self.stop = stop
        self.on_state = on_state
        self.argv = argv
        self.proc: subprocess.Popen[str] | None = None
        self.restarts = 0
        self.thread = threading.Thread(target=self.run, name=f"bed-{printer}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def line(self, text: str) -> None:
        try:
            obj = json.loads(text)
        except ValueError:
            _log(f"{self.printer}: monitor wrote a non-JSON line: {text[:200]}")
            return
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get("event"), dict):
            try:
                self.submit(event_from(self.printer, obj["event"]))
            except ValueError as exc:
                _log(f"{self.printer}: {exc}")
        if isinstance(obj.get("state"), dict) and self.on_state is not None:
            self.on_state(self.printer, obj["state"])

    def run(self) -> None:
        backoff = 10.0
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                self.proc = subprocess.Popen(self.argv(self.printer), stdout=subprocess.PIPE, text=True,
                                             stdin=subprocess.DEVNULL)
            except Exception as exc:  # no runtime (MissingDependency) / exec failure: retry later
                _log(f"{self.printer}: cannot start the bed monitor: {exc}")
            else:
                assert self.proc.stdout is not None
                for text in self.proc.stdout:
                    if text.strip():
                        self.line(text)
                code = self.proc.wait()
                if self.stop.is_set():
                    break
                _log(f"{self.printer}: bed monitor exited with {code}; restart in {backoff:.0f} s")
            self.restarts += 1
            if time.monotonic() - started > 600:
                backoff = 10.0
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 300.0)

    def close(self, timeout: float = 5.0) -> None:
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.thread.join(timeout)


# ---- the clear acknowledgement --------------------------------------------------------------

def _toolhead_z(adapter: Any) -> float | None:
    pos = (adapter.query("toolhead").get("toolhead") or {}).get("position")
    return pos[2] if isinstance(pos, list) and len(pos) > 2 and isinstance(pos[2], (int, float)) else None


def clear_ack(device: Device, ack: AckConfig, *, z: float | None, last_ack: float | None, now: float,
              adapter: Any = None) -> tuple[bool, str]:
    """Send `ack.command` once (see WRITES above). -> (sent, what happened)."""
    untrusted = [c.split()[0].upper() for c in ack.command if c.split()[0].upper() not in device.trusted_macros]
    if device.access != "full":
        return False, f"{device.name} is {device.access}: no writes"
    if untrusted:
        return False, f"{', '.join(untrusted)} not in {device.name}.trusted_macros"
    if last_ack is not None and now - last_ack < ack.debounce_s:
        return False, f"debounced (last ack {now - last_ack:.0f} s ago, window {ack.debounce_s:.0f} s)"
    if z is None or z < ack.min_z_mm:
        return False, f"bed Z {z} is unknown or below min_z_mm {ack.min_z_mm:g}"
    if adapter is None:
        from printer_ops import make_adapter

        adapter = make_adapter(device, timeout=60.0)  # Moonraker answers after the buzz ran (~10 s)
    st = adapter.status()  # re-read right before the write: the bed may have been jogged since the frame
    if st.state not in QUIET_STATES:
        return False, f"printer is {st.state} [{st.raw_state}]"
    z_now = _toolhead_z(adapter)
    if z_now is None or not math.isfinite(z_now) or z_now < ack.min_z_mm:
        return False, f"bed Z now {z_now} is unknown or below min_z_mm {ack.min_z_mm:g}"
    script = "\n".join(ack.command)
    adapter.run_gcode(script)
    return True, f"sent {' | '.join(ack.command)}"


# ---- the status tool ------------------------------------------------------------------------

STATUS_TIMEOUT_S = 90.0        # one camera check
STATUS_MOVE_TIMEOUT_S = 300.0  # with a move: two Z moves (each bounded at 60 s), the settle wait, the frame wait


def status_argv(printer: str, *, max_age: float | None = None, move: str = "auto") -> list[str]:
    """`bed_state.py status NAME --json` through cli.pyrun. `move`: auto (watch.bed.auto_view decides),
    never (--no-move) or force (--best-view: move even when auto_view is off)."""
    from cli.pyrun import tool_argv

    args = ["status", printer, "--json"]
    if max_age is not None:
        args += ["--max-age", f"{max_age:g}"]
    if move == "never":
        args.append("--no-move")
    elif move == "force":
        args.append("--best-view")
    elif move != "auto":
        raise ValueError(f"move must be auto, never or force, not {move!r}")
    return tool_argv(BED_DEPS, BED_TOOL, args)


def run_status(printer: str, *, move: str = "force", max_age: float | None = None,
               runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
               timeout: float = STATUS_MOVE_TIMEOUT_S) -> dict[str, Any]:
    """The verdict dict of `bed_state.py status NAME --json`; RuntimeError (with the tool's last line) when it
    cannot be had. The tool restores a moved bed in its own `finally`; the timeout is far above its worst case."""
    r = runner(status_argv(printer, max_age=max_age, move=move), capture_output=True, text=True, timeout=timeout)
    try:
        verdict = json.loads(r.stdout)
    except ValueError:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise RuntimeError(f"bed check failed (exit {r.returncode}): {tail[0][:300]}") from None
    if not isinstance(verdict, dict):
        raise RuntimeError(f"bed check returned {str(verdict)[:200]}")
    return verdict


def reference_note(device: Any) -> str:
    """One line saying which stored references the job watch's camera comparison will use for `device`, or that it
    will be BLIND (no evidence either way) and the command that fixes it (bed_refs.job_watch_note; the preflight
    `bed` line and the start of `printer watch --job` print it). Reads files only."""
    import bed_refs

    cfg = bed_config(device)
    return bed_refs.job_watch_note(device.name, plate=cfg.plate, max_age_days=cfg.reference_max_age_days)


__all__ = ["AUTO_VIEW_CLEARANCE", "AUTO_VIEW_FEED", "AUTO_VIEW_MIN", "AUTO_VIEW_SETTLE_S",
           "AUTO_VIEW_Z_FLOOR", "AUTO_VIEW_Z_TOP_MARGIN", "BED_DEPS", "BED_TOOL", "BED_VIEW_EVENT", "KINDS",
           "STATUS_MOVE_TIMEOUT_S", "STATUS_TIMEOUT_S", "AckConfig", "BedChild", "BedConfig", "Calibration",
           "bed_config", "calibration_path", "clear_ack", "event_from", "read_calibration", "read_state", "reference_note", "refs_dir",
           "run_status", "state_path", "status_argv", "transitions", "write_calibration", "write_state"]
