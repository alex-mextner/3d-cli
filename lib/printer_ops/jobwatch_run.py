"""jobwatch_run.py — `3d printer watch NAME --job`: the loop, the camera checks and the command line.

An agent starts it RIGHT AFTER `3d printer start NAME FILE --yes` (or `printer start ... --watch` does):

    3d printer watch u1 --job --yes --gcode print/part.gcode --out print/runs

It watches that ONE job until it ends. Every `--interval` (60 s; 15 s while layer 1 prints) and at the
checkpoints (a quarter, half and all of the first layer, 25/50/100 % of the job) it looks at the camera and at
the printer's own signals; on a lost print it PAUSES the job (never cancels it), saves the
frames and the klippy.log lines into `--out`, rings `tg call me --say ...` and sends the frame with `tg`.
Decisions are in jobwatch.py, the stop/alert steps in jobwatch_actions.py, the readings in jobwatch_sources.py.
The print-QUALITY monitor (stringing debris, a lost bead pattern, an uneven first layer: warnings only, never a
stop) runs on the same frames (jobwatch_quality.py) and writes its monitoring report when the watch ends.

NEVER: starts a print, moves an axis, resumes, sends G-code. The camera sees the plate at the print's own Z, so
nothing is moved to look. Exit codes: 0 the job ended and nothing was lost, 3 a lost print was found (the stop
was sent, or only attempted: see the outcome), 1 the watch could not run (no job, printer unreadable).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

from errors import InvalidArgument, UsageError
from printer_ops.base import PAUSED, PRINTING, PrinterCommError
from printer_ops.jobwatch import (
    DEFAULT_CHECKPOINTS,
    ON_FAIL,
    CMD,
    Checkpoint,
    Finding,
    JobConfig,
    JobJudge,
    Observation,
    PartReading,
    Verdict,
    decide,
    parse_checkpoints,
)
from printer_ops.jobwatch_actions import Bound, Responder, bind, find_tg
from printer_ops.jobwatch_quality import QualityWatch, run_quality_tool
from printer_ops.quality import QualityConfig, quality_config

USAGE = """3d printer watch NAME --job --yes [--on-fail auto|pause] [--gcode FILE.gcode] [--out DIR]
    [--interval S] [--checkpoints L1@25%,L1@50%,L1@100%,25%,50%,100%] [--dry-run | --tg-dry-run] [--no-quality]
    [--fixture SCENARIO.json] [--duration S] [--wait-start S]
  Watch ONE running print and PAUSE IT when it is lost. Start it right after `3d printer start NAME FILE --yes`
  (or give `start` --watch): it follows that job until it ends. Unlike the always-on `3d printer watch NAME`
  (read-only, alerts an agent) this one ACTS, so it needs --yes: you authorise a pause of this job.

  Every --interval (default 60 s, 15 s while layer 1 prints) and at the checkpoints (a quarter, half and all of
  the first layer — the first-layer marks need --gcode — and 25 / 50 / 100 % of the job) it checks:
    camera    the plate against an empty-plate baseline taken at the start of the job: the part's footprint is
              learnt from layer 3 on, then `part_gone` (little of it left), `part_moved`, `spaghetti` (much new
              material beyond it). A finding needs 2 readings of the last 4 (a toolhead over the part is not
              a finding). With the plate out of view, no baseline or no camera calibration to warp it, the
              camera says `blind` — never "gone".
    signals   the same Moonraker events as the always-on watch (filament runout, heater loss, bed off, exception,
              G-code error, homing lost) and the printer's own defect detection (`noodle` verdicts, p >= 0.8).
    quality   the PRINT-QUALITY monitor (printer_ops/quality.py, lib/print_quality.py): white stringing debris,
              a lost bead pattern (stripes, roughness, under-/over-extrusion) and an uneven first layer, judged
              against the job's OWN first layers (the first 4 readings with the part on the plate are the
              reference). It sends `tg --photo FRAME "<russian text>"` once per issue and level (warning, then
              severe) and NEVER pauses or cancels: a bad surface is the owner's call. A `notice` is only
              written to the report. When the job ends (or the watch stops) the MONITORING REPORT is written
              to DIR/<date>-NAME-monitor-report/ (report.json, report.md, worst-frame.jpg): readings per
              severity and issue, the alerts, the baseline, the worst frame. `--no-quality` or
              `<printer>.watch.quality: false` turns it off; `<printer>.watch.quality: {key: value}` tunes it
              (the QualityConfig fields).
  On a critical finding: the job is PAUSED (never cancelled), the frames + finding.json + the klippy.log lines of the job are saved
  to DIR/<date>-NAME-jobwatch/ (default ./print/runs), `tg call me --say "<russian text>"` rings the owner, then
  `tg --photo FRAME "<text>"` sends the picture. A warning (part moved, nothing seen, a heater drift) is a tg
  message with the frame and nothing is touched. The owner is called only for a lost print.

  --on-fail auto|pause  both PAUSE the job on a critical finding (runout, heater, lost part, spaghetti, noodle): the
                     watch never cancels (#789). `--on-fail cancel` is refused, and a config `on_fail: cancel` is
                     read as pause with a warning. A cancel is the owner's, on his fresh explicit consent for that
                     exact printer and job (`3d printer cancel NAME --yes --confirm-printer NAME --confirm-job F`).
  --gcode FILE       the sliced G-code: first-layer checkpoints and the layer of a stop
  --out DIR          evidence folder (default ./print/runs, else ~/.local/state/3d-cli/jobwatch/NAME/runs)
  --interval S       seconds between checks (60); --first-layer-interval S (15); --poll S between cheap polls (5)
  --checkpoints LIST extra checks (see above); `--checkpoints none` for the periodic one only
  --dry-run          nothing is sent to the printer or the phone: the stop and both tg commands are printed
  --tg-dry-run       the job is really stopped, the tg commands are only printed
  --no-quality       skip the print-quality monitor (and its report)
  --fixture FILE     no network at all: the printer and the camera come from a scenario file with saved frames
                     (implies --dry-run for the phone; a fixture printer records the stop it is given)
  --duration S       stop watching after S seconds (default: until the job ends)
  --wait-start S     wait this long for the job to be printing (120)
  --yes              required (not with --dry-run / --fixture): authorises the PAUSE of this job
  Config: `<printer>.watch.job: {interval_s, on_fail, min_view, confirm, window, arm_layer, out_dir, ...}` in
  printer-devices.yaml (the JobConfig fields, printer_ops/jobwatch.py); flags win.

  Exit: 0 job ended, nothing lost; 3 a lost print was found and the stop attempted; 1 could not run.

Examples:
  3d printer start u1 print/part.gcode --yes && 3d printer watch u1 --job --yes --gcode print/part.gcode
  3d printer watch u1 --job --yes --on-fail pause --out projects/chekhov/print/runs
  3d printer watch k1se --job --fixture tests/data/jobwatch/detached.json --dry-run"""

STATE_FILES = (
    "baseline.jpg",
    "baseline.json",
    "footprint.png",
    "candidate.png",
    "track.json",
    "candidate-track.json",
    "quality-frame.jpg",
    "quality-worst.jpg",
)


@dataclass
class Args:
    name: str
    yes: bool
    on_fail: str | None
    gcode: str | None
    out: str | None
    interval: float | None
    first_layer_interval: float | None
    poll: float | None
    checkpoints: str | None
    dry_run: bool
    tg_dry_run: bool
    fixture: str | None
    duration: float | None
    wait_start: float | None
    no_quality: bool = False


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(
            message, command=CMD, remediation=["See `3d printer watch --help`."]
        )


def on_fail_choice(value: str) -> str:
    """`--on-fail` value: `auto` and `pause` (the same), never `cancel`: the monitor only pauses (#789)."""
    if value == "cancel":
        raise InvalidArgument(
            "--on-fail",
            value,
            list(ON_FAIL),
            command=CMD,
            extra="The watch only PAUSES (use --on-fail pause or leave it out). A cancel is the owner's: it needs "
            "his fresh explicit consent for that exact printer and job, then `3d printer cancel NAME --yes "
            "--confirm-printer NAME --confirm-job FILE.gcode`; an agent never runs it on its own.",
        )
    if value not in ON_FAIL:
        raise InvalidArgument("--on-fail", value, list(ON_FAIL), command=CMD)
    return value


def parse_args(argv: list[str]) -> Args:
    p = _Parser(prog="3d printer watch NAME --job", add_help=False)
    p.add_argument("name")
    p.add_argument("--job", action="store_true", required=True)
    p.add_argument("--yes", action="store_true")
    p.add_argument("--on-fail", type=on_fail_choice)
    for flag in ("--gcode", "--out", "--checkpoints", "--fixture"):
        p.add_argument(flag)
    for flag in (
        "--interval",
        "--first-layer-interval",
        "--poll",
        "--duration",
        "--wait-start",
    ):
        p.add_argument(flag, type=float)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--tg-dry-run", action="store_true")
    p.add_argument("--no-quality", action="store_true")
    a = p.parse_args(argv)
    return Args(
        a.name,
        a.yes,
        a.on_fail,
        a.gcode,
        a.out,
        a.interval,
        a.first_layer_interval,
        a.poll,
        a.checkpoints,
        a.dry_run,
        a.tg_dry_run,
        a.fixture,
        a.duration,
        a.wait_start,
        a.no_quality,
    )


def legacy_job_settings(device_job: dict[str, Any]) -> dict[str, Any]:
    """`<printer>.watch.job` without the settings of the removed cancel policy (#789): `on_fail: cancel` is read as
    `pause` and `first_layer_max` (it only chose when to cancel) is dropped, each with a warning on stderr, so an
    old config still starts the watch instead of leaving the print unwatched."""
    given = dict(device_job)
    if given.pop("first_layer_max", None) is not None:
        print(
            "printer watch --job: watch.job.first_layer_max is ignored (it only chose when to cancel; the watch "
            "only pauses now, #789): remove it from the config",
            file=sys.stderr,
        )
    if given.get("on_fail") == "cancel":
        print(
            "printer watch --job: watch.job.on_fail: cancel is no longer honoured (monitoring only pauses, #789): "
            "pausing instead; change the config to on_fail: pause",
            file=sys.stderr,
        )
        given["on_fail"] = "pause"
    return given


def job_config(args: Args, device_job: dict[str, Any], default_out: Path) -> JobConfig:
    """The tuned defaults, then `<printer>.watch.job`, then the flags. `on_fail` is always `pause` in the end."""
    device_job = legacy_job_settings(device_job)
    known = {f.name for f in fields(JobConfig)}
    bad = sorted(set(device_job) - known)
    if bad:
        raise InvalidArgument("watch.job", ", ".join(bad), sorted(known), command=CMD)
    given: dict[str, Any] = {
        k: Path(v) if k == "out_dir" else v for k, v in device_job.items()
    }
    cfg = replace(JobConfig(out_dir=default_out), **given)
    over: dict[str, Any] = {}
    for flag, field_name in (
        ("interval", "interval_s"),
        ("first_layer_interval", "first_layer_interval_s"),
        ("poll", "poll_s"),
        ("on_fail", "on_fail"),
        ("wait_start", "wait_start_s"),
    ):
        if getattr(args, flag) is not None:
            over[field_name] = getattr(args, flag)
    if args.out:
        over["out_dir"] = Path(args.out)
    text = args.checkpoints if args.checkpoints is not None else DEFAULT_CHECKPOINTS
    over["checkpoints"] = () if text == "none" else parse_checkpoints(text)
    cfg = replace(cfg, **over)
    if (
        cfg.on_fail not in ON_FAIL
        or cfg.interval_s <= 0
        or cfg.poll_s <= 0
        or cfg.confirm < 1
    ):
        raise InvalidArgument(
            "watch.job",
            str(device_job),
            ["on_fail auto|pause, interval_s > 0, confirm >= 1"],
            command=CMD,
        )
    return replace(cfg, on_fail="pause")


def default_out_dir(name: str) -> Path:
    """`./print/runs` of the project when there is a `print/` folder, else the user state dir."""
    if Path("print").is_dir():
        return Path("print") / "runs"
    from cli.paths import state_dir

    return state_dir() / "jobwatch" / name / "runs"


# ---- checkpoints ------------------------------------------------------------------------------


class CheckpointTracker:
    """Which of the configured checkpoints this observation has just crossed (each once)."""

    def __init__(
        self, points: tuple[Checkpoint, ...], layer1: tuple[int, int] | None
    ) -> None:
        self.points, self.layer1 = points, layer1
        self.fired: set[Checkpoint] = set()

    def reached(self, p: Checkpoint, o: Observation) -> bool:
        if p.kind == "progress":
            return o.progress is not None and o.progress >= p.fraction
        if p.fraction >= 1.0:
            return (o.layer is not None and o.layer >= 2) or (
                self.layer1 is not None
                and o.file_position is not None
                and o.file_position >= self.layer1[1]
            )
        if self.layer1 is None or o.file_position is None:
            return False
        start, end = self.layer1
        return o.file_position >= start + p.fraction * (end - start)

    def crossed(self, o: Observation) -> list[str]:
        out = []
        for p in self.points:
            if p not in self.fired and self.reached(p, o):
                self.fired.add(p)
                out.append(str(p))
        return out


def first_layer_range(gcode: str | None) -> tuple[int, int] | None:
    """Byte range of layer 1 in the G-code (`;LAYER_CHANGE` offsets), None without a G-code or a second layer."""
    if not gcode:
        return None
    from printer_ops.evidence import scan_gcode

    starts = scan_gcode(Path(gcode)).starts
    return (starts[0], starts[1]) if len(starts) > 1 else None


# ---- the camera -------------------------------------------------------------------------------

PartTool = Callable[[list[str]], dict[str, Any]]


def run_part_tool(argv: list[str]) -> dict[str, Any]:
    """bed_part.py through cli.pyrun (numpy + OpenCV): its JSON answer, or a blind reading saying why not."""
    from cli.pyrun import tool_argv
    from printer_ops.bed import BED_DEPS

    try:
        r = subprocess.run(
            tool_argv(BED_DEPS, "bed_part.py", argv),
            capture_output=True,
            text=True,
            timeout=120,
        )
        return (
            dict(json.loads(r.stdout))
            if r.returncode == 0
            else {
                "status": "blind",
                "reason": f"the pixel tool failed (exit {r.returncode}): {(r.stderr or '')[-200:]}",
            }
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"status": "blind", "reason": f"the pixel tool failed: {exc}"}


class CameraCheck:
    """The job's files (baseline, footprint, frames) and the calls of the pixel tool."""

    def __init__(
        self, name: str, run_dir: Path, tool: PartTool, cfg: JobConfig
    ) -> None:
        self.name, self.dir, self.tool, self.cfg = name, run_dir, tool, cfg
        run_dir.mkdir(parents=True, exist_ok=True)
        self.n = 0
        self.last_sha: str | None = None
        self.selection_key: Any = None

    @property
    def reference(self) -> dict[str, Any] | None:
        """The receipt of the stored reference this run compares against (`baseline.json`: id, generation, hash,
        Z, light, ...), None before the first reading that had one. The job's own frames are never baselines."""
        try:
            doc = json.loads((self.dir / "baseline.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return doc if isinstance(doc, dict) and isinstance(doc.get("id"), str) else None

    def archive_state(self, keep_new: bool) -> Path:
        """Move ALL the image-space evidence made against the old reference (footprint, track, the candidates, the
        cached baseline) into `archive-<ts>/` of the run dir: never reused, never erased. `keep_new`: the candidate
        files of the reading just made are against the NEW reference and stay."""
        dest = self.dir / f"archive-{int(time.time())}"
        n = 0
        while dest.exists():
            n += 1
            dest = self.dir / f"archive-{int(time.time())}-{n}"
        names = ["footprint.png", "track.json", "baseline.jpg", "baseline.json"]
        if not keep_new:
            names += ["candidate.png", "candidate-track.json"]
        for name in names:
            if (self.dir / name).is_file():
                dest.mkdir(exist_ok=True)
                os.replace(self.dir / name, dest / name)
        return dest

    def keep_reference(self, nums: dict[str, Any]) -> str | None:
        """Keep a copy of the reference a reading used next to the run's files (`baseline.jpg` + the receipt
        `baseline.json`). -> why the run must relearn (None: nothing changed): the pixel tool says the reference the
        run used is no longer valid (a reset, an edited picture), or this reading used another reference / another
        ledger generation. The old image-space state is archived then (`archive_state`) and the caller's judge starts
        over."""
        keep_new = bool(nums.get("footprint_saved"))
        if nums.get("reference_dropped") is not None:
            nums["archived_to"] = str(self.archive_state(keep_new))
            return str(
                nums.get("reason")
                or "the reference this run compared against is no longer valid"
            )
        ref = nums.get("reference")
        if not isinstance(ref, dict) or not ref.get("image"):
            return None
        why = None
        switched = nums.get("reference_changed")
        if isinstance(switched, dict):
            why = (
                f"reference {switched.get('from')} -> {switched.get('to')} "
                f"(ledger generation {switched.get('generation_from')} -> {switched.get('generation_to')})"
            )
            nums["archived_to"] = str(self.archive_state(keep_new))
        key = ("id", "generation", "sha256")
        cached = self.reference
        if cached is not None and all(cached.get(k) == ref.get(k) for k in key):
            return why
        try:
            shutil.copyfile(str(ref["image"]), self.dir / "baseline.jpg")
        except OSError:
            return why
        (self.dir / "baseline.json").write_text(json.dumps(ref), encoding="utf-8")
        return why

    def reading(self, jpeg: bytes, o: Observation) -> PartReading:
        """One reading against the stored reference the pixel tool selects for this Z (bed_refselect.py): valid,
        lit, of this plate and camera. No reference, a revoked or changed one, a frame identical to the previous
        reading's, or a frame that is no evidence: blind (never `gone`)."""
        if o.z is None:
            return PartReading("blind", {"reason": "the toolhead Z is unknown"})
        sha = hashlib.sha256(jpeg).hexdigest()
        if sha == self.last_sha:
            why = "the camera frame is identical to the previous reading's (a stuck stream shows nothing new)"
            return PartReading("blind", {"reason": why, "frame_sha256": sha})
        self.last_sha = sha
        self.n += 1
        frame, annotated = (
            self.dir / f"frame-{self.n % 6}.jpg",
            self.dir / f"annotated-{self.n % 6}.jpg",
        )
        frame.write_bytes(jpeg)
        # Selection comes from the same live GET as this observation's filename.
        selection_args: list[str] = []
        relearn_selection = False
        if "object_selection" in o.extra:
            from printer_ops.object_selection import parse_selection
            try:
                selection = parse_selection(o.extra["object_selection"])
            except ValueError as exc:
                return PartReading("blind", {"reason": str(exc)}, str(frame))
            key = (o.filename, selection)
            if self.selection_key != key:
                self.archive_state(False)
                relearn_selection = True
                self.selection_key = key
            context_path = self.dir / "object-context.json"
            context_path.write_text(json.dumps({"filename": o.filename,
                "frame_sha256": sha, "selection": o.extra["object_selection"]}))
            selection_args = ["--object-context", str(context_path), "--job", o.filename or ""]
        elif self.selection_key is not None:
            return PartReading("blind", {"reason": "object selection telemetry unavailable"}, str(frame))
        argv = [
            "check",
            self.name,
            "--frame",
            str(frame),
            "--select",
            "--z",
            str(o.z),
            "--save-footprint",
            str(self.dir / "candidate.png"),
            "--save-track",
            str(self.dir / "candidate-track.json"),
            "--annotated",
            str(annotated),
            "--label",
            f"layer {o.layer} {o.progress or 0:.0%}",
            "--min-view",
            str(self.cfg.min_view),
            "--z-tol",
            str(self.cfg.z_tol_mm),
            "--json",
        ]
        for flag, name in (("--footprint", "footprint.png"), ("--track", "track.json")):
            if (self.dir / name).is_file():
                argv += [flag, str(self.dir / name)]
        if (cached := self.reference) is not None:
            argv += ["--prev-ref", str(cached["id"])]
            if isinstance(cached.get("generation"), int):
                argv += ["--prev-generation", str(cached["generation"])]
        nums = self.tool(argv + selection_args)
        if relearn_selection:
            nums["relearn"] = "active/excluded object selection changed; old footprint and votes discarded"
        if (relearn := self.keep_reference(nums)) is not None:
            nums["relearn"] = relearn
        return PartReading(
            str(nums.get("status", "blind")), nums, str(frame), str(annotated)
        )

    def learn(self, verdict: Verdict) -> None:
        """Keep this reading's changed mask (and the transform that carried the baseline onto it) as the
        part's footprint: armed / refreshed. The two move together or the footprint would not be carried."""
        if not (verdict.arm or verdict.refresh):
            return
        for cand, final in (
            ("candidate.png", "footprint.png"),
            ("candidate-track.json", "track.json"),
        ):
            if (self.dir / cand).is_file():
                os.replace(self.dir / cand, self.dir / final)


# ---- the loop ---------------------------------------------------------------------------------


class JobWatch:
    def __init__(
        self,
        source: Any,
        camera: CameraCheck,
        responder: Responder,
        cfg: JobConfig,
        tracker: CheckpointTracker,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        echo: Callable[[str], None] = print,
        quality: QualityWatch | None = None,
    ) -> None:
        self.source, self.camera, self.responder, self.cfg, self.tracker = (
            source,
            camera,
            responder,
            cfg,
            tracker,
        )
        self.clock, self.sleep, self.echo = clock, sleep, echo
        self.judge = JobJudge(cfg)
        self.quality = quality
        self.next_check = 0.0
        self.recheck_at: float | None = None
        self.ended = 0
        self.alerted: set[str] = set()
        self.pending_alerts: list[dict[str, Any]] = []
        self.failed_alerts: set[str] = set()
        self.unreadable = 0
        self.last_files: dict[str, str | None] = {}
        self.history: list[dict[str, Any]] = []

    def say(self, text: str) -> None:
        self.echo(f"[{time.strftime('%H:%M:%S', time.localtime(self.clock()))}] {text}")

    def due(self, o: Observation, now: float) -> bool:
        crossed = self.tracker.crossed(o)
        for label in crossed:
            self.say(f"checkpoint {label}")
        return (
            bool(crossed)
            or now >= self.next_check
            or (self.recheck_at is not None and now >= self.recheck_at)
        )

    def check(self, o: Observation, now: float) -> Verdict:
        jpeg: bytes | None = None
        try:
            jpeg = self.source.grab()
            o.part = self.camera.reading(jpeg, o)
        except (PrinterCommError, OSError) as exc:
            o.part = PartReading("blind", {"reason": f"camera: {exc}"})
        o.noodles = self.source.noodles()
        if o.part is not None and o.part.numbers.get("relearn"):
            # the reference changed under the run: what the judge learnt (armed, its votes) was made against the
            # old one. A fresh judge relearns; the printer's own signals stay active in it from this very reading.
            self.say(f"camera relearns: {o.part.numbers['relearn']}")
            self.judge = JobJudge(self.cfg)
        v = self.judge.step(o)
        self.camera.learn(v)
        if self.quality is not None and jpeg is not None:
            v.findings.extend(self.quality.check(jpeg, o))
        first = o.layer is not None and o.layer <= 1
        self.next_check = now + (
            self.cfg.first_layer_interval_s if first else self.cfg.interval_s
        )
        self.recheck_at = now + self.cfg.recheck_s if v.suspicious else None
        self.remember(o, v)
        return v

    def remember(self, o: Observation, v: Verdict) -> None:
        self.say(self.reading_line(o, v))
        if self.quality is not None and (note := self.quality.note()):
            self.say(note)
        if o.part is not None and o.part.frame:
            self.last_files = self.evidence_files(o.part)
        self.history = [
            *self.history[-20:],
            {
                "t": o.now,
                "layer": o.layer,
                "progress": o.progress,
                "label": v.label,
                "numbers": o.part.numbers if o.part else None,
            },
        ]

    @staticmethod
    def reading_line(o: Observation, v: Verdict) -> str:
        n = o.part.numbers if o.part is not None else {}
        ref = n.get("reference") if isinstance(n.get("reference"), dict) else None
        return (
            f"layer {o.layer}/{o.total_layer} {o.progress or 0:.0%} z {o.z}: camera {v.label}"
            + (
                f" changed {n.get('changed')} overlap {n.get('overlap')} outside {n.get('outside')}"
                if n.get("changed") is not None
                else ""
            )
            + (f" [reference {ref.get('id')} Z {ref.get('z')}]" if ref else "")
            + (
                f" ({n['reason']})"
                if n.get("status") == "blind" and n.get("reason")
                else ""
            )
            + "".join(f"; {x}" for x in v.notes)
        )

    def evidence_files(self, part: PartReading) -> dict[str, str | None]:
        """The pictures and receipts of the last reading that go into an incident's evidence folder."""
        baseline = self.camera.dir / "baseline.jpg"
        receipt = self.camera.dir / "baseline.json"
        return {
            "frame.annotated.jpg": part.annotated,
            "frame.raw.jpg": part.frame,
            **({"baseline.jpg": str(baseline)} if baseline.is_file() else {}),
            **({"baseline.json": str(receipt)} if receipt.is_file() else {}),
            "footprint.png": str(self.camera.dir / "footprint.png"),
            **({"object-context.json": str(self.camera.dir / "object-context.json")}
               if (self.camera.dir / "object-context.json").is_file() else {}),
        }

    def poll(self, now: float) -> Observation | None:
        try:
            o: Observation = self.source.poll(now)
        except PrinterCommError as exc:
            self.unreadable += 1
            self.say(f"printer unreadable ({self.unreadable}): {exc.message}")
            return None
        self.unreadable = 0
        return o

    def step(self, o: Observation, now: float) -> int | None:
        """One poll's work -> an exit code when the watch is over, else None."""
        if o.state not in (PRINTING, PAUSED):
            self.ended += 1
            if self.ended >= self.cfg.ended_polls:
                self.say(f"the job ended: the printer is {o.state}; nothing was lost")
                return 0
            return None
        self.ended = 0
        v = self.check(o, now) if self.due(o, now) else self.judge.signals_only(o)
        return self.handle(v.findings, o)

    def handle(self, findings: list[Finding], o: Observation) -> int | None:
        critical = [f for f in findings if f.critical]
        if critical:
            action = decide(findings)
            self.responder.respond(
                action,
                critical,
                layer=o.layer,
                files=self.last_files,
                extra={"observations": self.history, "action": action},
            )
            return 3
        self.retry_alerts(o)
        pending = {f.kind for item in self.pending_alerts for f in item["findings"]}
        fresh = [f for f in findings if f.kind not in self.alerted | self.failed_alerts | pending]
        if fresh:
            self.deliver_alert({"findings": fresh, "layer": o.layer,
                                "filename": o.filename, "files": self.alert_files(fresh),
                                "extra": {"observations": self.history, "action": "alert"},
                                "attempts": 0}, o.now)
        return None

    def deliver_alert(self, item: dict[str, Any], now: float) -> None:
        """Only successful transport acknowledges an alert; preserve original evidence for retries."""
        outcome = self.responder.respond("alert", item["findings"], layer=item["layer"],
                                         files=item["files"], extra=item["extra"])
        if any(s.ok and s.name in ("message", "message_plain") for s in outcome.steps):
            self.alerted.update(f.kind for f in item["findings"])
            return
        item["attempts"] += 1
        self.say(f"alert delivery FAILED (attempt {item['attempts']}/3); evidence {outcome.evidence_dir}")
        if item["attempts"] >= 3:
            self.failed_alerts.update(f.kind for f in item["findings"])
            return
        saved = Path(outcome.evidence_dir)
        item["files"] = {p.name: str(p) for p in saved.iterdir()
                         if p.name.startswith(("frame.", "baseline.", "footprint.", "object-context."))}
        item["next_at"] = now + 60
        self.pending_alerts.append(item)

    def retry_alerts(self, o: Observation) -> None:
        pending, self.pending_alerts = self.pending_alerts, []
        for item in pending:
            other_job = getattr(self.responder, "other_job", lambda: None)
            if o.filename != item["filename"] or other_job():
                self.say("discarded pending alert delivery after job identity changed")
            elif o.now >= item["next_at"]:
                self.deliver_alert(item, o.now)
            else:
                self.pending_alerts.append(item)

    def alert_files(self, fresh: list[Finding]) -> dict[str, str | None]:
        """The frames sent with an alert: the quality picture (debris marked) for a quality alert."""
        if self.quality is not None and all(
            f.kind.startswith("quality_") for f in fresh
        ):
            return {**self.quality.alert_files(), **self.last_files}
        return self.last_files

    def wait_for_job(self, deadline: float) -> bool:
        while self.clock() < deadline:
            o = self.poll(self.clock())
            if o is not None and o.state in (PRINTING, PAUSED):
                return True
            self.sleep(self.cfg.poll_s)
        return False

    def run(self, duration: float | None) -> int:
        """Watch until the job ends; the monitoring report is written whatever way the watch ends."""
        try:
            return self._run(duration)
        finally:
            self.report()

    def report(self) -> None:
        if self.quality is None:
            return
        folder, line = self.quality.finish(self.cfg.out_dir)
        if folder is not None:
            self.say(f"{line} -> {folder}")

    def _run(self, duration: float | None) -> int:
        start = self.clock()
        if not self.wait_for_job(start + self.cfg.wait_start_s):
            self.say("no job is printing: nothing to watch")
            return 1
        end = None if duration is None else self.clock() + duration
        while end is None or self.clock() < end:
            now = self.clock()
            o = self.poll(now)
            code = self.step(o, now) if o is not None else self.when_unreadable()
            if code is not None:
                return code
            self.sleep(self.cfg.poll_s)
        self.say("duration over: the watch stops, the job goes on unwatched")
        return 0

    def when_unreadable(self) -> int | None:
        if self.unreadable >= 12 and "unreadable" not in self.alerted:
            self.alerted.add("unreadable")
            self.responder.respond(
                "alert",
                [
                    Finding(
                        "printer_unreadable",
                        False,
                        "the printer has not answered for a minute",
                    )
                ],
                layer=None,
                files=self.last_files,
                extra={},
            )
        return None


@contextmanager
def one_watch_per_printer(name: str) -> Iterator[None]:
    """A second job watch for the same printer would double every alert and every stop: refused."""
    from cli.paths import state_dir

    path = state_dir() / "jobwatch" / f"{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UsageError(
                f"a job watch for {name} is already running",
                command=CMD,
                remediation=["One watch per printer; it ends with the job."],
            ) from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def require_authority(args: Args) -> None:
    if not (args.yes or args.dry_run or args.fixture):
        raise UsageError(
            "this watch PAUSES a physical job and needs --yes",
            command=CMD,
            remediation=[
                f"Authorise it: 3d printer watch {args.name} --job --yes",
                "Or rehearse: add --dry-run",
            ],
        )


def build_live(args: Args, cfg: JobConfig) -> tuple[Any, Any, Responder]:
    from printer_ops import adapter_by_name
    from printer_ops.camera import open_camera, require_camera
    from printer_ops.devices import get_device
    from printer_ops.jobwatch_sources import LiveSource
    from printer_ops.moonraker import MoonrakerAdapter
    from printer_ops.vision import KlippyLogTap

    adapter = adapter_by_name(args.name, command="printer")
    if not isinstance(adapter, MoonrakerAdapter):
        raise UsageError(
            f"{args.name} is a {adapter.kind} printer: the job watch needs Moonraker",
            command=CMD,
        )
    device = get_device(args.name)
    if device.access != "full" and not args.dry_run:
        from printer_ops.base import PrinterRefused

        raise PrinterRefused(
            f"{args.name} is {device.access}: it may not be paused",
            command=CMD,
            remediation=["Watch it dry: add --dry-run"],
        )
    camera = open_camera(device, require_camera(device, CMD))
    source = LiveSource(adapter, camera, KlippyLogTap(adapter.host, adapter.port))
    bound = bind(adapter)
    responder = Responder(
        adapter,
        bound,
        out_dir=cfg.out_dir,
        dry_run=args.dry_run,
        tg_dry_run=args.tg_dry_run,
        tg_binary=find_tg(),
        verify_s=cfg.verify_s,
        telegram_topic=cfg.telegram_topic,
    )
    return adapter, source, responder


def build_fixture(args: Args, cfg: JobConfig, clock: Any) -> tuple[Any, Any, Responder]:
    from printer_ops.jobwatch_sources import (
        FixtureAdapter,
        FixtureSource,
        Scenario,
        require_fixture_printer,
    )

    scenario = Scenario(Path(str(args.fixture)))
    require_fixture_printer(scenario, args.name)
    adapter = FixtureAdapter(args.name, scenario, clock)
    source = FixtureSource(scenario, clock, adapter)
    bound = Bound(args.name, scenario.filename, "FIXTURE")
    responder = Responder(
        adapter,
        bound,
        out_dir=cfg.out_dir,
        dry_run=args.dry_run,
        tg_dry_run=True,
        clock=clock,
        sleep=lambda s: None,
        verify_s=cfg.verify_s,
        telegram_topic=cfg.telegram_topic,
        evidence_fn=lambda p, j, d: "fixture: there is no klippy.log to fetch",
    )
    return adapter, source, responder


class VirtualClock:
    """Fixture time: `sleep` advances it, nothing waits."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def run(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE)
        return 0 if argv else 1
    args = parse_args(argv)
    require_authority(args)
    from printer_ops.devices import get_device

    device = get_device(args.name)
    cfg = job_config(
        args, dict((device.watch or {}).get("job") or {}), default_out_dir(args.name)
    )
    tracker = CheckpointTracker(cfg.checkpoints, first_layer_range(args.gcode))
    quality = quality_config(
        (device.watch or {}).get("quality"), getattr(device, "model", None)
    )
    with one_watch_per_printer(args.name):
        return _run_watch(args, cfg, tracker, quality)


def _run_watch(
    args: Args, cfg: JobConfig, tracker: CheckpointTracker, quality_cfg: QualityConfig
) -> int:
    from cli.paths import state_dir

    run_dir = state_dir() / "jobwatch" / args.name
    if args.fixture:
        clock = VirtualClock()
        _, source, responder = build_fixture(args, cfg, clock)
        sleep: Callable[[float], None] = clock.sleep
        now: Callable[[], float] = clock
    else:
        _, source, responder = build_live(args, cfg)
        sleep, now = time.sleep, time.time
    for name in (
        STATE_FILES
    ):  # a new job starts from nothing: no baseline or footprint of the last one
        (run_dir / name).unlink(missing_ok=True)
    camera = CameraCheck(args.name, run_dir, run_part_tool, cfg)
    quality = (
        None
        if args.no_quality or not quality_cfg.enabled
        else QualityWatch(
            args.name,
            run_dir,
            run_quality_tool,
            quality_cfg,
            cfg,
            responder.bound.filename,
        )
    )
    watch = JobWatch(
        source, camera, responder, cfg, tracker, clock=now, sleep=sleep, quality=quality
    )
    print(
        f"watching {args.name}: {responder.bound.filename} (job {responder.bound.job_id or '?'}), every "
        f"{cfg.interval_s:g} s, on-fail {cfg.on_fail}, evidence -> {cfg.out_dir}"
        + (" [DRY RUN: nothing is sent]" if args.dry_run else ""),
        flush=True,
    )
    print(reference_note(args.name), flush=True)
    return watch.run(args.duration)


def reference_note(name: str) -> str:
    """Which stored references the camera comparison will use for this job, or that it will be blind and how to fix
    it (printed at the start; the preflight `bed` line says the same)."""
    from printer_ops.bed import reference_note as note
    from printer_ops.devices import get_device

    try:
        return note(get_device(name))
    except Exception as exc:  # noqa: BLE001 — a note never stops the watch
        return (
            f"job watch camera: reference state unknown ({type(exc).__name__}: {exc})"
        )


__all__ = [
    "USAGE",
    "run",
    "parse_args",
    "job_config",
    "JobWatch",
    "CameraCheck",
    "CheckpointTracker",
    "VirtualClock",
]
