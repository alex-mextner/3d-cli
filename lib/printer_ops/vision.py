"""vision.py — camera frames, the printer's own detector, and the decision logic of `3d printer vision`.

WHAT: the stdlib half of camera failure detection (issue
https://github.com/alex-mextner/3d-cli/issues/150); the model and pixel work live in
lib/vision_detect.py (numpy/OpenCV/onnxruntime), which drives `VisionMonitor` below.
  * `MoonrakerCamera` grabs JPEG frames. On the Snapmaker U1 stock firmware there is no MJPEG
    streamer (nginx /webcam/ answers 502): the camera service `unisrv` writes
    `camera/monitor.jpg` about every 4 s, but only while a client keeps it awake with the
    JSON-RPC call `camera.start_monitor` (Snapmaker Orca does the same). `keepalive()` sends
    exactly that call; it wakes the camera and changes nothing else.
  * `KlippyLogTap` reads the U1's own detector. The U1 runs a YOLO "noodle" model on its NPU and
    Klipper's `defect_detection` logs every verdict to klippy.log. Moonraker does not expose
    the detector (`camera.detect_capture` -> -32601 Method not found), so the verdicts are
    read by tailing klippy.log with HTTP Range requests.
  * `FailureTracker` turns per-frame spaghetti scores into warning/critical levels. It follows
    the published Obico scheme (EWM of the score minus a long rolling baseline, thresholds
    0.38/0.78, escalation x1.75; obico-server backend/lib/prediction.py), re-implemented here.
  * `VisionMonitor` runs one step: frame -> score -> levels/camera checks/NPU verdicts ->
    edge-triggered `printer_ops.watch.Event`s (kinds vision_spaghetti, vision_camera_stale,
    vision_camera_dark, printer_noodle_verdict).

INVARIANTS: towards the printer only GETs plus `camera.start_monitor`. Never pause, cancel or
change detector settings from here; the user or the agent decides on the events.
"""

from __future__ import annotations

import ast
import email.utils
import hashlib
import http.client
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from printer_ops.base import PAUSED, PRINTING, PrinterCommError
from printer_ops.camera import MONITOR_PATH
from printer_ops.vision_disagreement import DisagreementTracker
from printer_ops.vision_evidence import EvidenceArchive, capture_metadata
from printer_ops.vision_early_layer import EarlyLayerWatch
from printer_ops.vision_protection import CaptureRetry

KEEPALIVE_S = (
    60.0  # camera.start_monitor renewal; the U1 monitor lapses after a few minutes
)
GRAB_RETRIES = (
    3  # monitor.jpg is rewritten in place, so a read can hit a half-written file
)
TAIL_BYTES = (
    64 * 1024
)  # first klippy.log read: the last 64 KiB (a few minutes of verdicts)
# A printer that did not answer for this long (a power cycle takes longer; a network blip or one
# slow poll does not) may have started another print of the SAME file; see `VisionMonitor.set_job`.
LOST_CONTACT_S = 90.0
# Progress (0..1) falling by more than this between two sightings of the same file is a new print.
PROGRESS_REGRESSION = 0.02


@dataclass
class Frame:
    ts: float  # wall clock when grabbed (s since epoch)
    jpeg: bytes
    modified: float | None  # Last-Modified of the snapshot, when the server sends it


# The K1 SE's mjpg-streamer (hardware encoder) pads frames with ~25 filler bytes after EOI.
EOI_TAIL_MAX = 64


def _jpeg_next_marker(data: bytes, offset: int, scanned: bool) -> int | None:
    if data[offset] == 0xFF:
        return offset
    if not scanned:
        return None
    offset = data.find(b"\xff", offset)
    return offset if 0 <= offset < len(data) - 1 else None


def _jpeg_segment_end(data: bytes, offset: int) -> int | None:
    if offset + 3 >= len(data):
        return None
    end = offset + 2 + int.from_bytes(data[offset + 2 : offset + 4], "big")
    return end if end <= len(data) else None


def _jpeg_standalone(marker: int) -> bool:
    """Byte stuffing, TEM and restart markers have no length-bearing payload."""
    return marker in (0x00, 0x01) or 0xD0 <= marker <= 0xD7


def _jpeg_end(data: bytes) -> int | None:
    """Find the real EOI, ignoring marker bytes inside APP/COM payloads and thumbnails."""
    offset, scanned = 2, False
    while offset + 1 < len(data):
        marker_offset = _jpeg_next_marker(data, offset, scanned)
        if marker_offset is None:
            return None
        offset = marker_offset
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
        elif _jpeg_standalone(marker):
            offset += 2
        elif marker == 0xD9:
            return offset + 2 if scanned else None
        else:
            end = _jpeg_segment_end(data, offset)
            if end is None:
                return None
            scanned = scanned or marker == 0xDA
            offset = end
    return None


def jpeg_frame(data: bytes, tail_max: int = 0) -> bytes | None:
    """The JPEG cut at its EOI, or None for a half-written monitor.jpg / non-JPEG body.

    At most `tail_max` filler bytes (beyond a zero tail) may follow EOI. Keep it 0 for a file
    rewritten in place: there an old padded frame's EOI+tail could close a half-new hybrid.
    The filler is dropped so a frozen camera with varying padding hashes as the same frame."""
    if len(data) <= 4 or data[:2] != b"\xff\xd8":
        return None
    end = _jpeg_end(data)
    # monitor.jpg rewritten in place can carry a zero tail of any length
    if end is None or len(data.rstrip(b"\x00")) - end > tail_max:
        return None
    return data[:end]


def is_complete_jpeg(data: bytes, tail_max: int = 0) -> bool:
    return jpeg_frame(data, tail_max) is not None


def _get(
    url: str, timeout: float, headers: dict[str, str] | None = None
) -> tuple[int, bytes, dict[str, str]]:
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(
        parts.hostname or "", parts.port or 80, timeout=timeout
    )
    try:
        conn.request(
            "GET",
            (parts.path or "/") + (f"?{parts.query}" if parts.query else ""),
            headers=headers or {},
        )
        r = conn.getresponse()
        return r.status, r.read(), {k.lower(): v for k, v in r.getheaders()}
    except http.client.HTTPException as exc:
        # IncompleteRead (monitor.jpg rewritten mid-response) etc. are not OSErrors; callers
        # retry/wrap OSError only, so convert here instead of crashing the live loop.
        raise OSError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _http_date(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return email.utils.parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return None


class MoonrakerCamera:
    """Snapshots from a Moonraker printer: its camera monitor file, or any snapshot URL/path."""

    def __init__(
        self,
        host: str,
        port: int = 7125,
        *,
        snapshot: str,
        keepalive: bool | None = None,
        timeout: float = 10.0,
        retry_delay: float = 1.0,
    ) -> None:
        self.host, self.port, self.timeout, self.retry_delay = (
            host,
            port,
            timeout,
            retry_delay,
        )
        self.url = snapshot if "://" in snapshot else f"http://{host}:{port}{snapshot}"
        # Only the Moonraker monitor file needs waking; a real streamer serves frames on its own.
        self.keepalive_enabled = (
            snapshot == MONITOR_PATH if keepalive is None else keepalive
        )
        # A camera streamer (mjpg-streamer, ustreamer, go2rtc) sends whole in-memory frames, so
        # encoder padding is safe there; a file under Moonraker's /server/files/ (the U1
        # monitor.jpg) is rewritten in place, so a tail could belong to the previous frame.
        in_place = (
            "/server/files/" in urlsplit(self.url).path
        )  # also behind a proxy prefix
        self.tail_max = 0 if in_place else EOI_TAIL_MAX
        self._last_keepalive = float("-inf")

    def keepalive(self, now: float | None = None) -> bool:
        """Send `camera.start_monitor` when the last one is older than KEEPALIVE_S.

        Fire-and-forget: Moonraker's repeater forwards it to unisrv and no reply comes back.
        Returns True when a call was sent."""
        now = time.time() if now is None else now
        if not self.keepalive_enabled or now - self._last_keepalive < KEEPALIVE_S:
            return False
        from printer_ops.ws import WebSocket, WebSocketError

        msg = {
            "jsonrpc": "2.0",
            "method": "camera.start_monitor",
            "params": {"domain": "lan", "interval": 0},
            "id": int(now * 1000),
        }
        try:
            with WebSocket.connect(
                self.host, self.port, "/websocket", timeout=self.timeout
            ) as ws:
                ws.send_text(json.dumps(msg))
        except (OSError, WebSocketError) as exc:
            raise PrinterCommError(
                f"camera keepalive to {self.host}:{self.port} failed: {exc}",
                command="printer vision",
            ) from exc
        self._last_keepalive = now
        return True

    def grab(self) -> Frame:
        """One complete JPEG. Retries a 5xx or a truncated body: unisrv rewrites the file in place
        and Moonraker then answers 500 (FileNotFoundError) or a short body."""
        last = ""
        for attempt in range(GRAB_RETRIES):
            if attempt:
                time.sleep(self.retry_delay)
            ts = time.time()
            sep = "&" if urlsplit(self.url).query else "?"
            try:
                status, data, headers = _get(
                    f"{self.url}{sep}t={int(ts * 1000)}", self.timeout
                )
            except OSError as exc:
                last = str(exc)
                continue
            if status != 200:
                last = f"HTTP {status}"
                continue
            frame = jpeg_frame(data, self.tail_max)
            if frame is None:
                last = f"incomplete JPEG ({len(data)} bytes)"
                continue
            return Frame(ts, frame, _http_date(headers.get("last-modified")))
        raise PrinterCommError(
            f"no camera frame from {self.url} after {GRAB_RETRIES} tries: {last}",
            command="printer vision",
            remediation=[
                "Check that the printer is on and its camera is enabled.",
                *(
                    [
                        "This camera writes the file only after camera.start_monitor "
                        "(sent automatically unless --no-keepalive)."
                    ]
                    if self.keepalive_enabled
                    else []
                ),
            ],
        )


# ---- the U1's own detector, read from klippy.log ----------------------------------------------

_VERDICT = re.compile(
    r"^(\d\d):(\d\d):(\d\d)\.(\d+):\[defect_detection\] response info: (\{.*\})\s*$"
)


@dataclass
class NpuVerdict:
    """One answer of the printer's camera detector (Snapmaker unisrv, YOLO on the NPU)."""

    ts: float
    label: str  # "noodle", "residue", ...
    prob: float  # obj_probs: the confidence the firmware thresholds (0.83 low / 0.80 high)
    area: float  # obj_areas: fraction of the frame covered by detections
    count: int


def _line_ts(h: str, m: str, s: str, frac: str, now: float) -> float:
    """klippy.log carries only the time of day (printer clock, UTC on the U1): attach the date of
    `now` (the printer's clock), or the day before when that would land in the future (a line
    from before midnight)."""
    today = datetime.fromtimestamp(now, timezone.utc)
    t = today.replace(
        hour=int(h),
        minute=int(m),
        second=int(s),
        microsecond=int(frac.ljust(6, "0")[:6]),
    )
    if t.timestamp() > now + 300:
        t -= timedelta(days=1)
    return t.timestamp()


def _line_verdicts(line: str, now: float) -> list[NpuVerdict]:
    match = _VERDICT.match(line)
    if not match:
        return []
    try:
        info = ast.literal_eval(match.group(5))
    except (ValueError, SyntaxError):
        return []
    result = info.get("result") if isinstance(info, dict) else None
    if not isinstance(result, dict):
        return []
    timestamp = _line_ts(
        match.group(1), match.group(2), match.group(3), match.group(4), now
    )
    out: list[NpuVerdict] = []
    for label, value in result.items():
        if not isinstance(value, dict) or "obj_probs" not in value:
            continue
        try:
            out.append(
                NpuVerdict(
                    timestamp,
                    str(label).strip().lower(),
                    float(value.get("obj_probs") or 0.0),
                    float(value.get("obj_areas") or 0.0),
                    int(value.get("obj_cnts") or 0),
                )
            )
        except (TypeError, ValueError):
            continue
    return out


def parse_klippy_verdicts(text: str, now: float | None = None) -> list[NpuVerdict]:
    now = time.time() if now is None else now
    out = [
        verdict for line in text.splitlines() for verdict in _line_verdicts(line, now)
    ]
    # The log is chronological; only the date is guessed. A line dated after a later line is
    # from an earlier day (a tail spanning midnight or a day of silence), not "just now".
    later = None
    for i in range(len(out) - 1, -1, -1):
        while later is not None and out[i].ts > later + 1:
            out[i] = replace(out[i], ts=out[i].ts - 86400)
        later = out[i].ts
    return out


def _content_start(value: str | None) -> int | None:
    m = re.match(r"bytes (\d+)-\d+/\d+", value or "")
    return int(m.group(1)) if m else None


def _content_total(value: str | None) -> int | None:
    m = re.match(r"bytes (?:\d+-\d+|\*)/(\d+)", value or "")
    return int(m.group(1)) if m else None


@dataclass
class KlippyLogTap:
    """Incremental reader of klippy.log over Moonraker (`/server/files/logs/klippy.log`)."""

    host: str
    port: int = 7125
    timeout: float = 10.0
    offset: int | None = None  # next byte to read; None = start at the tail
    _partial: bytes = field(default=b"", repr=False)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/server/files/logs/klippy.log"

    def poll(self, now: float | None = None) -> list[NpuVerdict]:
        """Verdicts logged since the previous poll. A file shorter than our offset (rotation)
        restarts at byte 0."""
        rng = f"bytes=-{TAIL_BYTES}" if self.offset is None else f"bytes={self.offset}-"
        try:
            status, data, headers = _get(self.url, self.timeout, {"Range": rng})
        except OSError as exc:
            raise PrinterCommError(
                f"klippy.log from {self.host}: {exc}", command="printer vision"
            ) from exc
        if status == 416:  # nothing new, or the file rotated below our offset
            total = _content_total(headers.get("content-range"))
            if total is not None and self.offset is not None and total < self.offset:
                self.offset, self._partial = 0, b""
            return []
        if status not in (200, 206):
            raise PrinterCommError(
                f"klippy.log from {self.host}: HTTP {status}", command="printer vision"
            )
        complete = self._consume(status, data, headers)
        # klippy.log times are the printer's clock; the monitor compares them with the host's.
        # Date the lines by the printer's own `Date:` header and shift them onto the host clock,
        # so a skewed printer clock neither hides nor replays verdicts.
        host_now = time.time() if now is None else now
        printer_now = _http_date(headers.get("date"))
        skew = 0.0 if printer_now is None or now is not None else printer_now - host_now
        verdicts = parse_klippy_verdicts(
            complete.decode("utf-8", "replace"), host_now + skew
        )
        return [replace(v, ts=v.ts - skew) for v in verdicts] if skew else verdicts

    def _consume(self, status: int, data: bytes, headers: dict[str, str]) -> bytes:
        start = (
            0 if status == 200 else (_content_start(headers.get("content-range")) or 0)
        )
        if (
            status == 200 and self.offset
        ):  # server ignored Range: skip what we already read
            data, start = data[self.offset :], self.offset
        end = start + len(data)
        if self.offset is None and start:  # tail read: the first line is cut, drop it
            data = data.split(b"\n", 1)[1] if b"\n" in data else b""
        self.offset = end
        complete, _, self._partial = (self._partial + data).rpartition(b"\n")
        return complete


@dataclass(frozen=True)
class PrintContext:
    """Where the print is, for the camera masks (vision_geometry.py): the current file, gcode Z,
    toolhead XY and the object footprints Klipper's exclude_object knows (convex hulls, mm)."""

    filename: str | None
    z: float
    x: float
    y: float
    objects: tuple[tuple[tuple[float, float], ...], ...] = ()


@dataclass
class ContextTap:
    """One read-only Moonraker query per frame: gcode_move, toolhead, print_stats, exclude_object."""

    host: str
    port: int = 7125
    timeout: float = 5.0

    @property
    def url(self) -> str:
        return (
            f"http://{self.host}:{self.port}/printer/objects/query?"
            "gcode_move=gcode_position&toolhead=position&print_stats=filename"
            "&exclude_object=objects"
        )

    def poll(self) -> PrintContext:
        try:
            status, data, _ = _get(self.url, self.timeout)
            if status != 200:
                raise OSError(f"HTTP {status}")
            st = json.loads(data)["result"]["status"]
            gz = st["gcode_move"]["gcode_position"]
            pos = st["toolhead"]["position"]
            objects = tuple(
                tuple((float(x), float(y)) for x, y in o.get("polygon") or [])
                for o in (st.get("exclude_object") or {}).get("objects") or []
            )
            return PrintContext(
                (st.get("print_stats") or {}).get("filename"),
                float(gz[2]),
                float(pos[0]),
                float(pos[1]),
                tuple(o for o in objects if len(o) >= 3),
            )
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise PrinterCommError(
                f"print position from {self.host}: {exc}", command="printer vision"
            ) from exc


# ---- per-frame score -> failure level ---------------------------------------------------------


@dataclass
class Box:
    x1: float  # normalized 0..1 frame coordinates
    y1: float
    x2: float
    y2: float
    conf: float


@dataclass
class Finding:
    """A non-spaghetti detector result for one frame (vision_scene.py: foreign object, moved part,
    stalled growth). Present while the condition holds; VisionMonitor turns it into one event per
    episode. `image`: an extra evidence JPEG saved next to the frame."""

    kind: str
    severity: str
    text: str
    data: dict[str, Any] = field(default_factory=dict)
    image: bytes | None = None


@dataclass
class FrameScore:
    """What the pixel side (vision_detect.py) reports for one frame."""

    p: float  # spaghetti score: sum of kept detection confidences (Obico's per-frame p)
    boxes: list[Box] = field(default_factory=list)
    luma: float = (
        128.0  # mean brightness 0..255 (classic check: lights off / lens covered)
    )
    # Stage 2 (vision_verify.py): failure probability of the strongest boxes (in `boxes` order,
    # which is strongest first) and q = sum(conf x probability). q None = no verifier ran, so
    # the tracker falls back to the raw p.
    probs: list[float] = field(default_factory=list)
    q: float | None = None
    masked: int = 0  # stage-1 boxes dropped by the static mask / bed-volume ROI
    findings: list[Finding] = field(default_factory=list)
    quality: dict[str, Any] | None = None

    @property
    def signal(self) -> float:
        """What the trend tracker consumes: the verified score when there is one."""
        return self.p if self.q is None else self.q


@dataclass(frozen=True)
class TrackerParams:
    """Obico 1st-gen hyperparameters (backend/config/settings.py, tuned for one frame per 10 s)
    with two U1-measured changes:
    * `warmup`: Obico ignores the first 30 frames of a print; on the U1 the model scores at most
      0.34 (median 0.00) on 4,095 healthy frames, so 6 frames (1 min) is enough and a print
      that fails right after a resume is still caught.
    * `prior_frames`: Obico's long-term baseline is the printer's lifetime mean (7200 frames).
      A freshly started monitor has no lifetime, so its first frames WERE the baseline: started
      in front of spaghetti it would subtract the spaghetti from itself and never alert. The
      baseline therefore starts as if `prior_frames` frames had scored 0 (the U1's median)."""

    ewm_span: int = 12
    short_win: int = 310
    long_win: int = 7200
    low: float = 0.38
    high: float = 0.78
    short_multiple: float = 3.8
    escalate: float = 1.75
    warmup: int = 6
    prior_frames: int = 100


INFO, WARNING, CRITICAL = "info", "warning", "critical"
# Verified q below this share of the raw p = the verifier disagrees with the detector. Measured
# 2026-10-14 on the U1: real spaghetti q/p 0.6-1.0, speckled-wall false positives 0.02-0.17.
VETO_RATIO = 0.3


@dataclass
class FailureTracker:
    params: TrackerParams = field(default_factory=TrackerParams)
    ewm: float = 0.0
    short_mean: float = 0.0
    long_mean: float = (
        0.0  # survives prints: the printer's own baseline (static clutter)
    )
    frames: int = 0  # frames in this print
    lifetime: int = -1  # -1 = not started: begins at params.prior_frames

    def __post_init__(self) -> None:
        if self.lifetime < 0:
            self.lifetime = self.params.prior_frames

    def reset_print(self) -> None:
        self.ewm = self.short_mean = 0.0
        self.frames = 0

    @staticmethod
    def _rolling(p: float, mean: float, count: int, win: int) -> float:
        return mean + (p - mean) / float(win if win <= count else count + 1)

    def update(self, p: float) -> str | None:
        """Feed one frame's score; returns None, WARNING or CRITICAL."""
        prm = self.params
        alpha = 2.0 / (prm.ewm_span + 1)
        self.ewm = p * alpha + self.ewm * (1 - alpha)
        self.short_mean = self._rolling(p, self.short_mean, self.frames, prm.short_win)
        self.long_mean = self._rolling(p, self.long_mean, self.lifetime, prm.long_win)
        self.frames += 1
        self.lifetime += 1
        if self._failing(prm.escalate):
            return CRITICAL
        return WARNING if self._failing(1.0) else None

    @property
    def adjusted(self) -> float:
        return self.ewm - self.long_mean

    def _failing(self, factor: float) -> bool:
        prm = self.params
        if self.frames <= prm.warmup:
            return False
        adj = self.adjusted / factor
        if adj < prm.low:
            return False
        return (
            adj > prm.high
            or adj > (self.short_mean - self.long_mean) * prm.short_multiple
        )


# ---- one monitoring step ----------------------------------------------------------------------


# Every label the U1 camera detector (unisrv `camera.detect_capture`) reports, from Snapmaker
# u1-klipper defect_detection.py and the U1's klippy.log (2026-10-16):
#   print-time check, request labels ['noodle'] (+ 'residue' when enabled): response_callback
#     pauses on noodle (CONFIRM_NOODLE, exception code 2) and residue (code 3);
#   start-of-print clean-bed check (DEFECT_DETECTION_DETECT_BED), request ['item']: the answer
#     also carries nozzle, legend_text and extrusion_line; only item decides (dirty bed, code 1);
#   nozzle check, request ['nozzle']: detect_dirty_nozzle reads a HIGH prob as "found, clean".
# A dirty-bed `item` makes the firmware pause at once (exception code 1), which `printer watch`
# reports as an exception; this event only adds the detector's own numbers.
class NpuLabel(NamedTuple):
    defect: bool
    meaning: str
    firmware: str  # what the U1 does about it, for the event text


NPU_LABELS: dict[str, NpuLabel] = {
    "noodle": NpuLabel(
        True, "loose filament (spaghetti)", "the U1 pauses itself after several hits"
    ),
    "residue": NpuLabel(
        True, "residue on the print", "the U1 pauses itself after several hits"
    ),
    "item": NpuLabel(
        True, "a foreign object on the bed", "the U1 pauses the start (dirty bed)"
    ),
    "nozzle": NpuLabel(False, "the nozzle itself", "no action"),
    "legend_text": NpuLabel(
        False, "the markings printed on the build plate", "no action"
    ),
    "extrusion_line": NpuLabel(False, "a purge/extrusion line on the bed", "no action"),
}
UNKNOWN_NPU_LABEL = NpuLabel(
    True, "a label this firmware version did not document", "check the camera"
)


@dataclass(frozen=True)
class MonitorLimits:
    stale_s: float = 120.0  # printing, but the frame has not changed for this long
    dark_luma: float = (
        20.0  # mean brightness below this while printing = cannot see the print
    )
    npu_threshold: float = 0.83  # the U1's own threshold at sensitivity "low"
    npu_quiet_s: float = 300.0  # no NPU hit for this long ends a noodle episode
    # NPU labels that are not defects (NPU_LABELS); unknown labels still count, so a defect
    # class added by a firmware update reaches the agent.
    npu_ignored_labels: frozenset[str] = frozenset(
        label for label, spec in NPU_LABELS.items() if not spec.defect
    )


_RANK: dict[str | None, int] = {None: 0, INFO: 1, WARNING: 2, CRITICAL: 3}


@dataclass
class _Edge:
    """Edge-triggered condition: fires once per episode, re-arms when it clears."""

    active: str | None = None  # current level (None = clear)
    episode: int = 0
    retry: CaptureRetry | None = None

    def rise(self, level: str | None) -> bool:
        if level != CRITICAL:
            self.retry = None
        fired = _RANK[level] > _RANK[self.active]
        if self.active is None and level is not None:
            self.episode += 1
        self.active = level
        return fired


@dataclass
class VisionMonitor:
    """Feed it frames (and optionally NPU verdicts); get watch Events back."""

    printer: str
    score: Callable[[bytes], FrameScore]
    annotate: Callable[[bytes, FrameScore], bytes] | None = None
    evidence_dir: Path | None = None
    limits: MonitorLimits = field(default_factory=MonitorLimits)
    # on FrameScore.signal (the verified score when stage 2 runs)
    tracker: FailureTracker = field(default_factory=FailureTracker)
    # The raw stage-1 trend, kept only to report what the verifier vetoed (info events).
    raw_tracker: FailureTracker = field(default_factory=FailureTracker)
    job: tuple[str, str | None] | None = None  # (state, filename) last seen
    progress: float | None = None  # 0..1 of the job last seen printing or paused
    lost_since: float | None = None  # first failed status poll of the current outage
    last_change: float | None = None  # when the frame last changed
    last_digest: int | None = None
    last_npu: NpuVerdict | None = (
        None  # the strongest recent hit of the printer's detector
    )
    _spaghetti: _Edge = field(default_factory=_Edge)
    _vetoed: _Edge = field(default_factory=_Edge)
    _disagreement: _Edge = field(default_factory=_Edge)
    _disagreement_watch: DisagreementTracker = field(
        default_factory=DisagreementTracker
    )
    _stale: _Edge = field(default_factory=_Edge)
    _dark: _Edge = field(default_factory=_Edge)
    _npu: _Edge = field(default_factory=_Edge)
    _findings: dict[str, _Edge] = field(default_factory=dict)  # per Finding.kind
    context: PrintContext | None = None
    evidence_pipeline: dict[str, Any] = field(default_factory=dict)
    evidence_error: str | None = None
    observed_started: float | None = None
    _archive: EvidenceArchive | None = field(default=None, repr=False)
    _storage: _Edge = field(default_factory=_Edge)
    _baseline_hashes: set[str] = field(default_factory=set, repr=False)
    print_duration: float | None = None
    review_clear_at: float | None = None
    review_clear_sha256: str | None = None
    review_clear_material_verified: bool = False
    _review_last_digest: str | None = field(default=None, repr=False)
    native_capture: dict[str, Any] = field(default_factory=dict)
    filament_used: float | None = None
    _native_job: tuple[str, str, float] | None = None
    _early_layer: EarlyLayerWatch = field(default_factory=EarlyLayerWatch)

    def lost_contact(self, now: float) -> None:
        """Keep the job and score history across a blip, but restart continuous observation.

        Only the first failure dates the outage for `set_job`. Missing status polls break the
        evidence sequence even when the same job returns before the new-print timeout.
        """
        self.review_clear_at = self.review_clear_sha256 = None
        self.review_clear_material_verified = False
        if self.lost_since is None:
            self.lost_since = now
        self._disagreement_watch.reset()
        self._disagreement.rise(None)

    def set_job(
        self,
        state: str,
        filename: str | None,
        progress: float | None = None,
        now: float | None = None,
        *,
        duration: float | None = None,
        native_job: tuple[str, str, float] | None = None,
    ) -> bool:
        """A new print starts a fresh per-print history; pause/resume of the same file keeps it.
        -> True when a new print started, so the caller can reset its own per-print state (the
        scorer's bed-change references).

        A print is new when the state turns PRINTING and: there was no job, or another file, or the
        last state seen was not printing/paused (the same file printed again); or, after the printer
        was out of reach for LOST_CONTACT_S or longer (`lost_contact`), the same file shows a
        progress lower than before by more than PROGRESS_REGRESSION (switched off during a job,
        started over after boot). A shorter gap with the same job is a blip and keeps everything.
        A native total-duration regression of more than one second also starts a new segment,
        including a reprint of the same filename whose idle transition was not observed."""
        now = time.time() if now is None else now
        gap = 0.0 if self.lost_since is None else now - self.lost_since
        self.lost_since = None
        started = self._job_started(
            state, filename, progress, gap, duration, native_job
        )
        if started:
            self._early_layer.reset()
            self._lower_findings()
            self._spaghetti.rise(None)
            self._vetoed.rise(None)
            self._native_job = native_job
            self.review_clear_at = self.review_clear_sha256 = None
            self.review_clear_material_verified = False
            self._review_last_digest = None
            self.observed_started = now
            self._archive = None
            self._baseline_hashes.clear()
            self.context = None
            self.last_change = self.last_digest = None
            self.tracker.reset_print()
            self.raw_tracker.reset_print()
            self._disagreement_watch.reset()
            self._disagreement.rise(None)
        if state not in (PRINTING, PAUSED):
            self._native_job = None
            self.print_duration = None
            self.progress = None
        elif progress is not None or started:
            self.progress = progress
        if state == PRINTING and (duration is not None or started):
            self.print_duration = duration
        if native_job is not None:
            self._native_job = native_job
        self.job = (state, filename)
        return started

    def _job_started(
        self,
        state: str,
        filename: str | None,
        progress: float | None,
        gap: float,
        duration: float | None,
        native_job: tuple[str, str, float] | None,
    ) -> bool:
        if state != PRINTING:
            return False
        if (
            self.job is None
            or self.job[1] != filename
            or self.job[0] not in (PRINTING, PAUSED)
        ):
            return True
        return (
            self._progress_regressed(gap, progress)
            or self._duration_restarted(duration)
            or (
                native_job is not None
                and self._native_job is not None
                and native_job != self._native_job
            )
        )

    def _lower_findings(self) -> None:
        for edge in self._findings.values():
            edge.rise(None)

    @property
    def observed_job_id(self) -> str | None:
        return self._archive.job_id if self._archive is not None else None

    @property
    def replay_dir(self) -> Path | None:
        return self._archive.directory if self._archive is not None else None

    def observation_evidence(self) -> dict[str, Any]:
        """Current uncertainty, separate from zero detector scores and worker liveness."""
        return self._early_layer.evidence()

    def resolve_early_review(self, observed_job_id: str) -> bool:
        if not observed_job_id or observed_job_id != self.observed_job_id:
            return False
        self._early_layer.resolve()
        return True

    def _progress_regressed(self, gap: float, progress: float | None) -> bool:
        return (
            gap >= LOST_CONTACT_S
            and progress is not None
            and self.progress is not None
            and progress < self.progress - PROGRESS_REGRESSION
        )

    def _duration_restarted(self, duration: float | None) -> bool:
        return (
            duration is not None
            and self.print_duration is not None
            and duration + 1.0 < self.print_duration
        )

    @property
    def printing(self) -> bool:
        return self.job is not None and self.job[0] == PRINTING

    def step(
        self, frame: Frame | None, now: float | None = None
    ) -> tuple[FrameScore | None, list[Any]]:
        """Score one frame (None = the grab failed); returns (score, events). Spaghetti and
        camera checks run only while printing; idle frames just update the stale clock."""
        self.review_clear_at = self.review_clear_sha256 = None
        self.review_clear_material_verified = False
        now = (frame.ts if frame is not None else time.time()) if now is None else now
        if frame is not None:
            digest = hash(frame.jpeg)
            if digest != self.last_digest or self.last_change is None:
                self.last_change, self.last_digest = now, digest
        elif self.last_change is None:
            self.last_change = now
        events: list[Any] = []
        if not self.printing:
            self._reset_idle()
            return None, events
        stale_for = now - self.last_change
        if self._stale.rise(WARNING if stale_for >= self.limits.stale_s else None):
            events.append(
                self._event(
                    "vision_camera_stale",
                    WARNING,
                    self._stale,
                    f"camera picture has not changed for {stale_for:.0f} s while printing; "
                    "spaghetti checks are blind until it updates",
                    frame,
                    None,
                    {"stale_s": round(stale_for)},
                )
            )
        if self._stale.active or frame is None:
            self._disagreement_watch.reset()
            self._disagreement.rise(None)
            return None, events
        s = self.score(frame.jpeg)
        s.findings += self._early_findings(frame, s)
        self._capture_evidence(frame, s)
        if self._dark.rise(WARNING if s.luma < self.limits.dark_luma else None):
            events.append(
                self._event(
                    "vision_camera_dark",
                    WARNING,
                    self._dark,
                    f"camera picture is dark (mean brightness {s.luma:.0f}/255) while printing; "
                    "is the chamber light off or the lens covered?",
                    frame,
                    s,
                    {"luma": round(s.luma, 1)},
                )
            )
        events += self._spaghetti_events(frame, s, now)
        events += self._finding_events(frame, s, now)
        events += self._storage_events()
        self._review_clear(frame, s, now)
        return s, events

    def _early_findings(self, frame: Frame, score: FrameScore) -> list[Finding]:
        return self._early_layer.update(
            frame,
            self.context,
            self.job[1] if self.job else None,
            score.quality,
            self.filament_used,
            visible=score.luma >= self.limits.dark_luma,
        )

    def _review_clear(self, frame: Frame, score: FrameScore, now: float) -> None:
        digest = hashlib.sha256(frame.jpeg).hexdigest()
        changed = digest != self._review_last_digest
        self._review_last_digest = digest
        if frame.modified is not None and not (
            now - self.limits.stale_s <= frame.modified <= now + 5.0
        ):
            return
        if not changed or not score.luma >= self.limits.dark_luma or score.findings:
            return
        if self._early_layer.blocks_detector_clear(score.quality):
            return
        if not (
            score.p < self.tracker.params.low
            and (score.q is None or score.q < self.tracker.params.low)
        ):
            return
        if (
            self.tracker._failing(1.0)
            or self.raw_tracker._failing(1.0)
            or self._disagreement.active
            or self._disagreement_watch.confirmed
        ):
            return
        self.review_clear_at, self.review_clear_sha256 = frame.ts, digest
        quality = score.quality or {}
        self.review_clear_material_verified = (
            quality.get("presence_observed") is True
            and quality.get("presence_basis") == "first_layer_comparison"
        )

    def _storage_events(self) -> list[Any]:
        if not self._storage.rise(WARNING if self.evidence_error else None):
            return []
        return [
            self._event(
                "vision_evidence_unavailable",
                WARNING,
                self._storage,
                "camera evidence could not be retained; later image review is incomplete",
                None,
                None,
                {"evidence_error": self.evidence_error},
            )
        ]

    def _reset_idle(self) -> None:
        self._disagreement_watch.reset()
        for edge in (
            self._stale,
            self._dark,
            self._spaghetti,
            self._vetoed,
            self._disagreement,
        ):
            edge.rise(None)
        for edge in self._findings.values():
            edge.rise(None)
        self.last_change = self.last_digest = (
            None  # idle frames are not fetched: restart the clock
        )

    def _score_data(self, s: FrameScore) -> dict[str, Any]:
        return {
            "p": round(s.p, 3),
            "q": None if s.q is None else round(s.q, 3),
            "trend": round(self.tracker.adjusted, 3),
            "boxes": [
                {**{k: round(v, 4) for k, v in vars(b).items()}, "verified": prob}
                for b, prob in zip(
                    s.boxes,
                    [round(x, 3) for x in s.probs]
                    + [None] * (len(s.boxes) - len(s.probs)),
                    strict=True,
                )
            ],
        }

    def _spaghetti_events(self, frame: Frame, s: FrameScore, now: float) -> list[Any]:
        level = self.tracker.update(s.signal)
        raw = self.raw_tracker.update(s.p) if s.q is not None else None
        data = self._score_data(s)
        events: list[Any] = []
        if self._alert_edge(self._spaghetti, level, frame, now) and level is not None:
            what = (
                "print looks like spaghetti"
                if level == CRITICAL
                else "possible spaghetti"
            )
            events.append(
                self._event(
                    "vision_spaghetti",
                    level,
                    self._spaghetti,
                    f"{what} on camera ({self._describe(s)}, trend {self.tracker.adjusted:.2f}); "
                    "look at the frame and pause if it is real",
                    frame,
                    s,
                    data,
                )
            )
        # The detector alone would have alerted but the verifier disagrees (it confirms less
        # than VETO_RATIO of the raw score): an info event (to subscribers that asked for info)
        # so an agent can audit the veto. Sustained strong disagreement also requests
        # independent review below. A verified failure whose trend just
        # lags the raw one is not a veto.
        vetoed = (
            INFO
            if raw is not None
            and level is None
            and s.q is not None
            and s.q < VETO_RATIO * s.p
            else None
        )
        if self._vetoed.rise(vetoed) and vetoed is not None:
            events.append(
                self._event(
                    "vision_spaghetti_vetoed",
                    INFO,
                    self._vetoed,
                    f"the spaghetti detector fires but the verifier sees no loose filament "
                    f"({self._describe(s)}, raw trend {self.raw_tracker.adjusted:.2f}); "
                    "detectors disagree; this does not establish that the print is healthy",
                    frame,
                    s,
                    {**data, "raw_trend": round(self.raw_tracker.adjusted, 3)},
                )
            )
        events += self._review_disagreement(frame, s, now, raw, level, data)
        return events

    def _review_disagreement(
        self,
        frame: Frame,
        s: FrameScore,
        now: float,
        raw: str | None,
        level: str | None,
        data: dict[str, Any],
    ) -> list[Any]:
        review = self._disagreement_watch.update(
            qualifying=(
                raw == CRITICAL
                and level != CRITICAL
                and s.q is not None
                and s.q < VETO_RATIO * s.p
                and s.luma >= self.limits.dark_luma
            ),
            now=now,
            jpeg=frame.jpeg,
        )
        if self._disagreement_watch.confirmed and not review:
            return []  # repeated bytes do not publish evidence or end the active episode
        if not self._disagreement.rise(WARNING if review else None) or not review:
            return []
        return [
            self._event(
                "vision_detector_disagreement",
                WARNING,
                self._disagreement,
                "persistent strong spaghetti detections disagree with the crop verifier; "
                "a print failure has NOT been ruled out. Inspect the raw camera frame "
                "independently; do not treat the verifier's veto as a healthy print",
                frame,
                s,
                {
                    **data,
                    "raw_trend": round(self.raw_tracker.adjusted, 3),
                    "review_required": True,
                    "confirmation": "unresolved",
                },
            )
        ]

    def _alert_edge(
        self, edge: _Edge, level: str | None, frame: Frame, now: float
    ) -> bool:
        if edge.rise(level):
            return True
        return edge.retry is not None and edge.retry.take(
            self.native_capture,
            frame.jpeg,
            frame.ts,
            now=now,
            modified=frame.modified,
            max_age_s=self.limits.stale_s,
        )

    def _event_key(self, kind: str, severity: str, edge: _Edge) -> str:
        if severity == CRITICAL and edge.retry is not None and edge.retry.number:
            return edge.retry.last_key
        return f"{self.printer}:{kind}:{edge.episode}:{severity}"

    def protection_outcomes(self, events: list[Any], receipts: object) -> None:
        """Only the native guard can re-arm an unsent critical capture; routing a message cannot."""
        received = receipts if isinstance(receipts, dict) else {}
        for event in events:
            edge = (
                self._spaghetti
                if event.kind == "vision_spaghetti"
                else self._findings.get(event.kind)
            )
            if edge is None or edge.active != CRITICAL or event.severity != CRITICAL:
                continue
            if event.key != self._event_key(event.kind, event.severity, edge):
                continue
            edge.retry = CaptureRetry.from_receipt(
                event,
                received.get(event.key),
                self._native_job,
                edge.retry,
            )
            if edge.retry is not None and self._native_job is None:
                # A fresh guard history read can identify this segment. Earlier captures
                # remain unbound; their archived native proof is never rewritten.
                self._native_job = edge.retry.job

    def _finding_events(self, frame: Frame, s: FrameScore, now: float) -> list[Any]:
        """One event per episode of each Finding kind; a kind absent from this frame clears."""
        active = {f.kind: f for f in s.findings}
        out = []
        for kind in sorted(set(self._findings) | set(active)):
            edge = self._findings.setdefault(kind, _Edge())
            f = active.get(kind)
            if (
                self._alert_edge(edge, None if f is None else f.severity, frame, now)
                and f is not None
            ):
                out.append(
                    self._event(
                        kind, f.severity, edge, f.text, frame, s, dict(f.data), f.image
                    )
                )
        return out

    @staticmethod
    def _describe(s: FrameScore) -> str:
        if s.q is None:
            return f"score {s.p:.2f}, {len(s.boxes)} region(s)"
        sure = sum(x >= 0.5 for x in s.probs)
        return (
            f"verified score {s.q:.2f} of raw {s.p:.2f}: {sure} of {len(s.probs)} checked "
            "region(s) look like loose filament"
        )

    def npu(self, verdicts: list[NpuVerdict], now: float) -> list[Any]:
        """The printer's own detector: one warning per noodle episode, while printing."""
        ignored = self.limits.npu_ignored_labels
        hits = [
            v
            for v in verdicts
            if v.label not in ignored and v.prob >= self.limits.npu_threshold
        ]
        if hits:
            self.last_npu = max(hits, key=lambda v: v.prob)
        recent = (
            self.last_npu is not None
            and now - self.last_npu.ts < self.limits.npu_quiet_s
        )
        if (
            not self._npu.rise(WARNING if self.printing and recent else None)
            or self.last_npu is None
        ):
            return []
        top = self.last_npu
        spec = NPU_LABELS.get(top.label, UNKNOWN_NPU_LABEL)
        return [
            self._event(
                "printer_noodle_verdict",
                WARNING,
                self._npu,
                f"printer's own AI camera sees {top.label}: {spec.meaning} "
                f"(p {top.prob:.2f}, {top.area * 100:.0f}% of the frame); {spec.firmware}",
                None,
                None,
                {
                    "label": top.label,
                    "prob": top.prob,
                    "area": top.area,
                    "hits": len(hits),
                },
            )
        ]

    def _event(
        self,
        kind: str,
        severity: str,
        edge: _Edge,
        text: str,
        frame: Frame | None,
        score: FrameScore | None,
        data: dict[str, Any],
        image: bytes | None = None,
    ) -> Any:
        from printer_ops.watch import Event

        data = dict(
            data
        )  # Evidence paths/errors belong to this event, not its sibling events.
        if frame is not None:
            data.update(self.native_capture)
            data["frame_captured_at"] = frame.ts
            data["frame_source_modified"] = frame.modified
            data["raw_sha256"] = hashlib.sha256(frame.jpeg).hexdigest()
            if self.evidence_dir is not None:
                self._retain_evidence(kind, frame, score, data, image)
        if severity == CRITICAL and edge.retry is not None and edge.retry.number:
            data["protection_retry_of"] = edge.retry.origin_key
            data["protection_retry_number"] = edge.retry.number
        ts = frame.ts if frame is not None else time.time()
        event = Event(
            self.printer,
            kind,
            severity,
            text,
            data,
            key=self._event_key(kind, severity, edge),
            ts=ts,
        )
        if data.get("evidence_manifest"):
            from printer_ops.vision_evidence import add_event

            try:
                add_event(Path(data["evidence_manifest"]), event.to_json())
            except Exception as exc:
                data["evidence_error"] = (
                    f"event metadata could not be saved: {type(exc).__name__}: {exc}"
                )
                self.evidence_error = data["evidence_error"]
        return event

    def _retain_evidence(
        self,
        kind: str,
        frame: Frame,
        score: FrameScore | None,
        data: dict[str, Any],
        image: bytes | None,
    ) -> None:
        from printer_ops.vision_evidence import atomic_bytes

        try:
            path = self._save(kind, frame, score)
            raw_path = str(path.with_suffix(".raw.jpg"))
            manifest = path.with_suffix(".json")
            capture = json.loads(manifest.read_text())
            data.update(
                frame=str(path),
                raw_frame=raw_path,
                evidence_manifest=str(manifest),
                replay_dir=str(path.parent),
                raw_sha256=capture["raw_sha256"],
                evidence_captured_at=capture["captured_at"],
                evidence_source_modified=capture["source_modified"],
                observed_job_id=capture["observed_job_id"],
            )
            # Existing subscription messages enumerate data.frames outside their truncated
            # numerical payload. Keep the legacy marked data.frame and expose the raw input.
            previous = data.get("frames", [])
            data["frames"] = [
                raw_path,
                *(previous if isinstance(previous, list) else [previous]),
            ]
            if image is not None:
                evidence = path.with_suffix(".evidence.jpg")
                atomic_bytes(evidence, image)
                data["evidence"] = str(evidence)
        except Exception as exc:
            # Annotation, serialization and storage are optional to failure detection.
            # Preserve the alarm; process-control exceptions still propagate.
            data["evidence_error"] = (
                f"camera evidence could not be saved: {type(exc).__name__}: {exc}"
            )
            self.evidence_error = data["evidence_error"]

    def _capture_evidence(self, frame: Frame, score: FrameScore) -> None:
        # Capture selection never changes detector, notification or pause thresholds.
        # Baselines are the monitor's first distinct frames, not a healthy-print label.
        baseline = len(self._baseline_hashes) < self.tracker.params.warmup
        if self.evidence_dir is None or not (
            baseline
            or score.p >= self.tracker.params.low
            or score.findings
            or self._early_layer.pending
            or score.luma < self.limits.dark_luma
            or self.evidence_error
        ):
            return
        try:
            previous_segment = self.observed_job_id
            self._save(
                "vision_baseline" if baseline else "vision_observation", frame, score
            )
            if (
                previous_segment is not None
                and previous_segment != self.observed_job_id
            ):
                self._disagreement.rise(None)
                self._lower_findings()
            if baseline:
                self._baseline_hashes.add(hashlib.sha256(frame.jpeg).hexdigest())
            self.evidence_error = None
        except Exception as exc:
            self.evidence_error = (
                f"camera evidence could not be saved: {type(exc).__name__}: {exc}"
            )

    def _save(self, kind: str, frame: Frame, score: FrameScore | None) -> Path:
        assert self.evidence_dir is not None
        if self._archive is None:
            self._archive = EvidenceArchive(
                self.evidence_dir,
                self.printer,
                frame.ts if self.observed_started is None else self.observed_started,
            )
        data = (
            self.annotate(frame.jpeg, score)
            if self.annotate and score and score.boxes
            else frame.jpeg
        )
        metadata = capture_metadata(self, frame, score)
        metadata["baseline_vs_suspicious"] = (
            "monitor_warmup" if kind == "vision_baseline" else "suspicious"
        )
        metadata["baseline_is_healthy_label"] = False
        return self._archive.save(frame.jpeg, data, metadata)
