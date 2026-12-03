# `3d printer vision` — watch the printer camera for failed prints

Issue: [#150](https://github.com/alex-mextner/3d-cli/issues/150). Events go through the same
dispatcher and sinks as [`3d printer watch`](printer.md) (stdout JSONL, `tg`, `steer`, `exec`
from the device's `watch:` block in `printer-devices.yaml`).

## Usage

```text
3d printer vision NAME [--interval S] [--once] [--save OUT.jpg] [--dry-run] [--min-severity LEVEL]
                       [--snapshot URL|PATH] [--no-keepalive] [--no-npu] [--evidence DIR] [--verbose]
                       [--no-verify] [--no-geometry] [--scene] [--no-detach] [--no-quality] [--model | --no-model]
3d printer vision eval --pos PATH... --neg PATH... [--every N] [--warmup N] [--interval S]
                       [--lead-in N] [--printer NAME] [--no-verify] [--scene] [--no-detach] [--json]
                       [--model [--model-class CLASS]]
3d printer vision record NAME DIR [--interval S] [--max N] [--timeout S] [--snapshot URL|PATH] [--no-keepalive]
3d printer vision fetch-model [--tier a|b|all]
3d printer vision doctor [NAME...] [--json]
3d printer vision fit-head --class CLASS --pos PATH... --neg PATH... [--every N] [--l2 X]
                       [--fpr R] [--folds N] [--out FILE] [--json]
```

- `NAME` — a Moonraker printer from `3d printer list` that has a camera. Where the frames come
  from is the printer's `watch.vision.camera` ([Fleet registry](printer.md#cameras-watchvisioncamera):
  the U1 is `moonraker-monitor`, the rooted K1 SE `mjpg-streamer` on `:8080`); a printer without
  one is refused with `no camera`, never given another printer's camera path.
- `--interval` — seconds between frames (default 10; the thresholds were tuned for 10 s).
- `--once` — score the current frame, print one JSON verdict and exit; `--save` also writes the
  frame (with detection boxes when there are any).
- `--snapshot` — camera URL or Moonraker path, overriding the printer's `watch.vision.camera`.
- `--no-keepalive` — do not send `camera.start_monitor` (only `moonraker-monitor` cameras need it; see U1 camera below).
- `--no-npu` — do not read the printer's own detector verdicts from klippy.log (read only where the printer has one: `watch.vision.npu`, default on for a `moonraker-monitor` camera).
- `--evidence` — where camera evidence is saved (default `~/.local/share/3d-cli/vision/evidence/`,
  respecting `XDG_DATA_HOME`). It is durable private data, not a re-downloadable cache.
- `--no-verify` — skip stage 2 (the CLIP verifier); the trend then runs on the raw Obico score,
  which on the U1 fires on speckled walls. For debugging only.
- `--no-geometry` — ignore the camera calibration (no bed-volume mask, no bed-change or part-detached detectors).
- `--no-detach` — skip the part-detached check (`vision_part_detached`, below); same as `detach: false` in the
  device's `watch: vision:` block, which can also hold a mapping that tunes it. With `--once` the report adds
  `detach_gap` (0..1, null = the check abstained) and `part_detached` (gap at or above the absolute threshold).
- `--no-quality` — skip the print-quality tier (below) and its per-print monitoring report; same as
  `watch.quality: false`. With `--once` the report adds a `quality` block: the numbers
  (`fleck_frac`, `order`), the ABSOLUTE verdict of that one frame (`level`, `issue`, `basis`) — a single
  frame has no job baseline, so it is a hint to look at the frame — and `findings` lists
  `quality_<issue>_<level>`. Without the print position (Z) it says `status: blind` and why.
- `--scene` — also run the bed-change detectors (`vision_foreign_object`, `vision_part_moved` — against a
  3-12 min reference and, for slow drift, a 15-60 min one — and `vision_no_growth`). Off by default: they are still noisy (see
  [printer-vision-tuning.md](../research/printer-vision-tuning.md)). Same as `scene: true` in the
  device's `watch: vision:` block. Needs the camera calibration (a usage error without it).
- `--model` / `--no-model` — tier (b), the whole-frame vision model (see "Three tiers" below):
  `--model` forces it on (downloads the 173 MB weights on first use, structured error when it
  cannot), `--no-model` turns it off; without either the device's `watch.vision.model.enabled`
  decides, and when that is unset it is on exactly when the weights are already cached
  (`fetch-model` caches them; a live loop never starts a download by itself). `guard` never uses it.
- `eval` — replay footage: each `--pos`/`--neg` path is a directory of frames, one image, or a
  video (a U1 timelapse `.mp4`); each path counts as one print. Prints per-frame
  precision/recall/false-positive rate at several score thresholds, and whether the live
  tracker would have raised an alert on each sequence.
  `eval --model` also scores every frame with tier (b) (no cadence, no debounce) and prints, for
  `--model-class` (default `spaghetti`; `part_detached`, `empty_bed`) taking the `--pos` frames as
  that class, precision/recall/FPR at thresholds 0.1..0.9, the mean score of every class per
  side, the worst negatives and the seconds per frame, for the device it ran on.
- `record` — while the printer prints or is paused, save every frame with the print context (state, Z,
  objects) into `DIR` (`meta.jsonl`), for `eval --printer NAME` later. In any other state it saves nothing
  and says so on stderr; `--timeout S` makes it exit 1 when no frame was saved within S seconds (without it
  it waits for a print), `--max N` stops after N frames.
- `fetch-model` — download the weights now (otherwise the first run does it): `--tier a` the
  Obico detector and the CLIP verifier, `--tier b` the tier (b) model, `all` (default) both.
  Idempotent: a cached file that passes its sha256 is not fetched again. The labelled frames the tier (b)
  experiments use are public: [Alex-Ultra/3d-cli-print-failure-frames](https://huggingface.co/datasets/Alex-Ultra/3d-cli-print-failure-frames)
  (CC-BY-4.0, revision `3ac6790305246b7282ccd10a0f6a69f1761cdbcd`; provenance and sanitation in
  [printer-vision.md](../research/printer-vision.md)).
- `doctor` — read-only deployment check: for every printer with a camera (or the given NAMEs) it asks
  `systemctl --user show` about `3d-printer-vision@NAME` and `3d-printer-watch@NAME` and **exits 1 when a running
  service carries `--dry-run`** (events are printed, never delivered), with the commands to fix it. See
  "Deploying the services".
- `fit-head` — fit tier (b)'s logistic head for one class on labelled frames you provide
  (`--pos` shows the condition, `--neg` must not raise it; directories, images or videos),
  report block cross-validation and write `~/.cache/3d-cli/vision/models/tier-b-head.json`
  (other classes already in the file are kept). `--fpr` (default 0.005) sets the threshold at
  that quantile of the out-of-fold negatives; `--l2` the ridge strength; `--every N` keeps one
  frame in N. Frames come from `vision record`, sorted into folders by you.
  What a head can and cannot do (held-out numbers, 2026-10-23, [printer-vision.md](../research/printer-vision.md)):
  for `part_detached` a head fitted on public bed-camera videos reaches only AUROC 0.60 against the
  healthy frames of the same videos (0.45 zero-shot), 1 % recall at 1 % false positives, and it scored
  the original U1 panel frame in the 1st percentile of healthy frames: do not enable that class from a
  head fitted on third-party frames; fit it on frames recorded from your own camera and check it with
  held-out prints first. For spaghetti the zero-shot prompts and tier (a) are better than a frozen-feature head.
- Training and evaluation beyond `fit-head` (partial fine-tune, held-out experiments) run through the
  dev tools in `tools/vision_train/`, on the owner's laptop over ssh (`THREED_TRAIN_HOST`, default
  `home`; 6 GiB GPU, job capped at 4.5 GiB VRAM, 6 threads, `nice -n 10`, stopped when the load average
  passes 12), never on the workstation, Runpod, or `65.21.40.51` (no GPU: it only keeps a second copy of
  weights). They are not part of the `3d` runtime and need no flag here.

## What it detects

| kind | severity | when |
|---|---|---|
| `vision_spaghetti` | warning, then critical | the trend of the verified score q crosses the alert / the escalated threshold while printing |
| `vision_spaghetti_vetoed` | info | the raw detector's trend would warn, but the verifier confirms less than 0.3 of it; this is unresolved disagreement, not proof of a healthy print |
| `vision_detector_disagreement` | warning | strong raw detections remain at the existing critical level while the verifier disagrees for 30 s and at least three distinct frames; requires independent visual review, never authorizes a pause |
| `vision_early_layer_unverified` | warning | the existing quality measurement has not verified visible material during the first layers despite three distinct captures with increasing extrusion; requests OMP review and retains the concern beyond the early phase, never directly authorizes a pause |
| `vision_part_detached` | warning, then critical | the printed part looks lifted/peeled off the plate: bare build plate shows where the near wall of the part should be (details below); on by default with the camera calibration; a confident critical finding can qualify for the configured pause policy |
| `vision_model_spaghetti` | warning | tier (b): the whole-frame model scores loose filament >= 0.5 on 3 model runs (30 s apart) in a row; a second opinion next to `vision_spaghetti`, never a pause |
| `vision_model_part_detached`, `vision_model_empty_bed` | warning | tier (b), **off by default** (no skill zero-shot): only with a fitted head (`fit-head`) or a `threshold` in `watch.vision.model`; `vision_model_empty_bed` is only judged once the print is at least `min_z` (10 mm) high |
| `quality_stringing_warning`, `quality_stringing_severe` | warning | the print-quality tier: white stringing debris on the plate, against the print's own first layers (below); a WARNING event with the marked frame, once per issue and level, **never a pause** |
| `quality_texture_*`, `quality_first_layer_*` | warning | the bead pattern got lost with no debris (stripes, roughness, under/over-extrusion) / an uneven first layer (absolute floor) |
| `quality_<issue>_notice` | info | the first sign of the same; only subscribers that asked for info |
| `vision_foreign_object`, `vision_part_moved` | warning | only with `--scene`: something new on the bed outside the parts / a part's silhouette changed |
| `vision_no_growth` | info | only with `--scene`: the newest layers of a part look empty (under- or no extrusion) |
| `printer_noodle_verdict` | warning | the U1's own NPU detector logs a defect label (table below) at or above 0.83 (once per episode, 5 min quiet ends it) |
| `vision_camera_stale` | warning | printing, but the picture has not changed (or could not be fetched) for 120 s |
| `vision_camera_dark` | warning | printing with a mean brightness below 20/255 (light off, lens covered) |

Each event fires once per episode. Camera events (`vision_*`) carry the saved frame path in
`data.frame` (with boxes); `printer_noodle_verdict` comes from the log and has no frame.
The camera and detection code itself only sends `camera.start_monitor` to the printer.
Its events enter the shared dispatcher: the [configured critical pause policy](#pause-without-an-agent)
may pause a verified failure after ownership and current-job checks. Review other findings with
`3d printer status` or Fluidd and pause manually when needed.

### When the detector and verifier disagree

A verifier veto is not confirmation that the print is healthy. If the raw detector remains at
its existing critical level, the verified score remains below 30% of it, and at least three
distinct bright frames span 30 seconds, `vision_detector_disagreement` requests independent
review. The event is a warning with `review_required: true` and `confirmation: unresolved`.
It never changes the verified score or authorizes a hardware pause. Brief spikes, the existing
U1 texture regression, unchanged camera bytes and dark frames do not confirm this request.
The confirmation resets on a new print, missing camera evidence or resolved disagreement.

Saved camera evidence includes `raw_frame`, the unmodified JPEG bytes, alongside `frame`,
the separate display image (annotated when detections exist), `evidence_manifest` (JSON) and
`replay_dir`. By default the first six distinct frames observed by a monitor are retained as
`monitor_warmup` baselines, including zero scores.
An observed new print, including a native total-duration reset with the same filename,
starts a separate archive and warm-up. A process restart creates a new observation segment;
it does not claim that the monitor saw the actual print start.
They are not labelled healthy and are not necessarily the print's first minute: a worker may
adopt a job that is already running. Every later distinct frame at the existing raw warning
floor, with a detector finding, with pending early-layer uncertainty, or with a camera alarm is
retained before notification edge or cooldown suppression. Early uncertainty also retains
zero-score captures. Recording does not change the existing detector or pause thresholds.

Each observed job segment has a private directory and `meta.jsonl` index. The manifest retains
capture/source timestamps, raw and annotated SHA-256 hashes, original scores, tracker state,
available print position/footprints, pipeline configuration/source hashes, expected model
weight hashes and emitted events.
The local `observed_job_id` is explicitly not a native printer job ID. Live captures also record
read-only native history observations immediately before and after camera acquisition: exact
job ID, filename and native start time, plus host observation timestamps. The two identities
must agree and bracket the actual camera acquisition timestamp. An unavailable or changed
binding stays explicit as `native_binding_error`; it cannot authorize OMP or camera-event
PAUSE. The ordinary alarm remains available even if binding or disk persistence fails.
Host acquisition timestamps are not compared with the printer's native clock as a substitute
for job identity. Missing context stays unknown. Worker restarts and repeated attempts of the
same filename create separate segments; native identity changes also reset the observation.
Repeated JPEG bytes reuse the saved image; `last_observed_at`, observation count and latest
observation are recorded separately without refreshing the original capture time or making
the picture count as new visual evidence. A live event retains its own acquisition time
(`frame_captured_at`) and native binding; `evidence_captured_at` identifies the original stored
capture when the same JPEG bytes are reused.

If an enabled automatic pause was refused because the camera capture could not be bound,
or a native status/history communication read failed before PAUSE, a continuing critical finding
may be offered again on a distinct, fresh, correctly bound frame of that same native job.
For a failed native read, the expected job must come from the original full capture proof;
an unavailable current-job observation remains unknown. The guard must explicitly confirm
that no PAUSE was sent.
A disabled policy, an existing pause claim, an attempted or unknown action, and missing
outcome evidence never authorize this retry. All normal pause guards apply again.

The raw path is also listed in `frames` so subscriber messages include it when numerical data
is truncated. Images and manifests are published atomically; files and containing directories
are synced before success is reported. New directories use mode 0700 and image, manifest and
index files use mode 0600. A storage failure
keeps the original alarm with `evidence_error`, records that error in the same cycle status,
emits `vision_evidence_unavailable`, and never
advertises an unwritten path. The loop reports a storage failure/recovery once per change.
If an index append or sync fails, the segment is marked incomplete and the next successful
capture starts a new segment. Its metadata links the incomplete predecessor and the lost
capture with `restored: false`; it does not claim to recover missing bytes. Indexed replay
rejects an explicitly incomplete segment instead of silently using a corrupt sequence.
There is no automatic pruning of retained incidents; pending investigations are not deleted.
Old cache evidence is left readable, but cannot acquire missing original JPEGs retroactively.

Reanalyse one retained segment with the existing pixel evaluator:

```bash
3d printer vision eval --pos ~/.local/share/3d-cli/vision/evidence/PRINTER-SEGMENT --printer PRINTER --json
```

Here `--pos` is a label supplied for that evaluation, not an automatic confirmation that the
print failed. The evaluator takes only indexed raw images, verifies their capture hashes,
and uses their saved timestamps and available print context with the model and configuration
selected by the current command. Original pipeline metadata is retained for comparison; it is
not silently substituted for the requested current configuration. It never scores overlays as extra
camera frames and rejects missing or changed indexed inputs. Legacy raw/overlay directories
select the raw files; older annotation-only footage has no recoverable original input.
Selected frames and warm-up baselines are not the full video, so this does not reproduce all
omitted healthy frames or establish the original temporal decision. No replay controls hardware.

The K1 incident regression replays recorded numerical scores and timestamps with synthetic,
distinct frame bytes. Under that assumption the policy requests review, but the recorded
sequence still produces no critical event and does not itself authorize native PAUSE.
The raw incident JPEGs were not retained, so the replay cannot establish their uniqueness,
improved model accuracy or reliable early adhesion detection. A printer without calibrated
geometry still has no default dedicated detach check.

Early adhesion remains a separate detection limit: the calibrated detached-part check needs
usable camera geometry and starts at Z 1.5 mm; the uncalibrated fixed-bed fallback needs a
verified fixed camera/bed relationship. The whole-frame model leaves `part_detached` and
`empty_bed` classes disabled by default because their measured zero-shot results were
unreliable. The K1 quality profile has no absolute first-layer warning floor by default.
Saved monitor baselines make future early frames available for investigation; they do not
establish detection accuracy for the missing first-layer footage of this incident.


### Early layers that have not been visually verified

With the existing quality tier enabled, the live monitor now records whether presence was
actually measured during the first layers (`first_layer_z`, normally 0.8 mm), unavailable
because that measurement was blind, or merely assumed after that phase. The initial comparison
reference is labelled `first_layer_baseline` with unknown presence: it may already contain a
part and is not a measurement of absence. It cannot clear an unresolved concern. While the printer
is printing, three distinct, increasing-time raw captures with increasing native
`filament_used` confirm an early *uncertainty*. They produce
`vision_early_layer_unverified`, a warning eligible for the configured OMP review.
This confirmation is independent of the six-frame spaghetti warm-up: at the default 10-second
cadence the three active captures can span 20 seconds. It uses the existing quality
measurement and does not claim that missing or detached material has been proved.

Once observed, pending uncertainty survives the end of the first-layer phase. An assumed
presence above that phase cannot clear it. Zero-score captures continue to be archived while
it is pending. Actual measured presence, a fresh native-job-bound OMP `CLEAR` or
`CONFIRMED_FAILURE` resolution, or a new native job ends the local early concern. An
`UNRESOLVED` review does not. A restored unresolved early incident also requires actual
presence evidence before a low detector score can clear its durable review budget.
Repeated JPEG bytes, missing extrusion, idle state and unavailable print context cannot
create a new confirmed early warning. If monitoring first starts after the early phase,
it cannot reconstruct missing early observations; previously persisted unresolved review
context can be restored with fresh captures from the same native job.

This path is disabled with `--no-quality` or `watch.quality: false`. It does not enable the
uncalibrated fixed-bed detector, alter the existing ML thresholds or directly pause a printer.
The historical incident's missing raw first-layer frames still prevent an accuracy claim
about that specific detachment.

### The part-detached check (`vision_part_detached`)

Tier (a): OpenCV only, one frame, no history. The calibration projects each part footprint's prism
(bed to the current layer) into the picture; its near side wall is the band between the base edge on the plate
and the newest layer. The plate colour is learnt from the bed pixels outside the part in the same frame, and
`gap` is the share of the eroded wall band with that colour. Warning: `gap ≥ 0.25`, or `gap` ≥ 0.12 above the
lowest gap of this print, for 3 frames in a row; critical: the rise stays ≥ 0.25 for 12 frames. It abstains
(no event) on a grey plate (chroma < 25), without enough visible plate, below 1.5 mm, or without footprints.
The detector itself emits an event. A critical, non-low-confidence result can qualify for the
[configured critical pause policy](#pause-without-an-agent); the separate
[`printer guard`](#one-job-automatic-pause) acts on confirmed spaghetti only. The U1 incident it
was written for, the numbers on the real frame (gap 0.52), its limits and its unmeasured false-positive rate:
[printer-vision-detached-part.md](../research/printer-vision-detached-part.md). Tuning:

```yaml
watch:
  vision:
    detach: {gap_abs: 0.25, gap_rise: 0.12, gap_crit: 0.25, persist: 3, persist_crit: 12}  # or false
```

**Without a calibration** (the K1 SE and any printer without `lib/data/vision/<model>-camera.yaml`) there is no
footprint prism, so the check above is off. A lower-confidence **fallback** exists for printers whose camera and
bed do not move against each other (a verified gantry-moves-Z camera arrangement): `fixed_bed` learns the footprint
instead. In the first minutes of the print it takes 6 frames 20 s apart and keeps what is not plate colour inside the
plate polygon in *all* of them (the moving toolhead is not), then reports `vision_part_detached` when that learnt
footprint turns into bare plate. It is **opt-in, warning only (never critical), flagged `confidence: low` in the
event, and unvalidated on a real failure** (only synthetic frames: no K1 frame of a detached part exists).

```yaml
watch:
  vision:
    fixed_bed: true                      # polygon = watch.bed.roi; or {roi: [[x, y], ...], baseline_frames: 6, baseline_gap_s: 20}
```

It cannot work on a printer whose bed moves against the camera (U1-style bed-moves-Z without a calibration: the
learnt footprint slides in the picture with every layer) and it abstains on a grey plate.

## One-job automatic pause

Receiving a critical alert from `watch` or `vision` does not prove a printer was paused;
check the configured policy and its recorded outcome. The separate `guard` command explicitly
authorizes an automatic native PAUSE of one current Moonraker job:

```bash
3d printer guard u1 --job-id 00006D --yes
3d printer guard u1 --job-id 00006D --dry-run --interval 10 --evidence ~/.cache/3d-cli/guard-check
```

Get the actual native job ID from Moonraker history immediately after the start is acknowledged.
`--job-id` is required; a filename alone cannot distinguish repeated attempts of the same file.
The printer is positional: use `printer guard NAME`, not the `-n/--name` selector reserved
for `printer todo`/`issues`; the CLI rejects that selector with the positional spelling.
The guard binds the latest `in_progress` history record's job ID, filename and start time to
the printer's current `printing` state. It refuses read-only and non-Moonraker devices and
disarms on a pause, completion, cancellation, another job, or a reset print duration. It never
resumes or cancels and never changes firmware detection settings.

The guard uses the configured camera, geometry and existing Obico/CLIP scorer and failure
thresholds. The verifier must be enabled. Two consecutive **distinct, fresh frames** must
reach the existing critical trend with verified failure regions. It checks frame acquisition
time, source `Last-Modified` when supplied, JPEG content changes and brightness; old, repeated,
dark, unverified or unreadable evidence cannot authorize a pause. Healthy frames decay old
failure history. Scene findings and native NPU log entries alone do not trigger this guard.
An undecodable frame, OpenCV processing error, or ONNX Runtime `Fail`, `RuntimeException`,
`EngineError` or `EPFail` during scoring produces `blind` with `score_error` and clears the
temporal evidence. Valid later frames can recover. Other exceptions, including programming
errors and model/input-contract errors, propagate; identity, state-file and PAUSE failures
are outside the scoring handler. A JPEG warning alone does not imply a decoding failure.
The existing first-six-frame warmup and model limitations remain: this does not guarantee
recognition of an intact displaced panel before it turns into visible spaghetti.
Every blind outcome replaces the complete failure tracker, including its long-term baseline;
repeated interrupted warmups cannot train away a later real failure.

The current policy is version 1, with a 30-second maximum frame age and a 10-second default
capture interval (`--interval` accepts 2..30 seconds). Shorter intervals change the elapsed
time represented by the existing frame-count tracker. Keep 10 seconds for its tested cadence.
Acquisition continuity has a separate limit: the greater of 30 seconds or the configured
interval plus a 2-second scheduling margin. Thus `--interval 30` tolerates a small capture
delay, while the default still discards temporal evidence after a gap over 30 seconds.
This margin never increases the maximum age of an individual frame, including the final
freshness check immediately before PAUSE.
When polling outruns the camera, a fresh duplicate produces `waiting` with
`camera_ready: false`. It adds no confirmation, does not reset a continuous trend, and does
not advance the last distinct image's acquisition time. A stale, invalid or reordered frame,
or a gap beyond that continuity limit, still produces `blind` and resets the full tracker.
The guard remembers the last 64 unique JPEG hashes in insertion order. Repeated reads do
not refresh their position, and elapsed time or blindness does not clear this bounded cache.
Only 64 newer unique images can evict an old image; this is a recent replay check, not a
history of every image in the job. Frozen or alternating cached images therefore cannot
refresh the continuity bound, even without source timestamps. When supplied, `Last-Modified`
must not move backward from the latest accepted distinct image's source timestamp; this
high-water mark survives blindness and a duplicate's rewritten header cannot advance it.
Equal source timestamps are allowed for distinct images because HTTP
timestamps may have coarser resolution than the camera.
`--evidence DIR` changes the saved-frame directory; the default is `~/.cache/3d-cli/guard`.
`--dry-run` records `would_pause` and exits without a PAUSE, job or motion command, or an
attempt claim. Camera keepalive (`camera.start_monitor`) still runs when configured.

**Clock synchronization is a precondition.** The guard host, Moonraker history and camera
server must use synchronized wall clocks. Acquisition time must not be in the host's future
and must be at or after the native job start. When supplied, `Last-Modified` must also be at
or after that start, no more than 30 seconds old, and no more than 5 seconds ahead of the host.
The guard does not estimate offsets, change clocks or relax these checks. A `blind` reason
identifies a future acquisition, future source timestamp, source age, or pre-job image;
clock skew is a possible cause, not a proven diagnosis. Compare host/printer time and obtain
a new frame before claiming readiness. If that cannot resolve the diagnostic within a
30-second readiness check, treat the guard as unavailable and inspect the clock/camera
instead of waiting indefinitely. For an active print, this requires operator attention;
the guard does not pause from missing evidence.

Decisions are printed as JSONL and saved atomically to
`~/.local/state/3d-cli/guard/NAME.status.json` (XDG paths apply). `armed` means the scorer is
loaded and the native job is bound (`camera_ready: false`). A fresh `observing` record with
`camera_ready: true`, `frame_ts` and, when available, `frame_modified` establishes that a
usable frame has passed through the policy.
Check its `pid`, `ts`, `job_id`, `filename`, `action: pause`, `authorized: true`,
`dry_run: false` and `policy_version: 1`. A dead process, stale status, `waiting` or `blind` record does
not establish protection.

Before PAUSE, the guard saves the raw evidence and an exclusive durable claim at
`~/.local/state/3d-cli/guard/NAME-JOBID.json`, then re-reads the current native job and checks
frame age again. If that final read has a communication error, or the same job's evidence
expires before the request, it durably releases only its own definitely-unsent claim and
returns to `blind` with all temporal evidence reset. New usable frames can recover. A changed
job, manual pause or reset duration at that final read also releases the owned unsent claim,
then disarms. This does not resume the printer or automatically rearm the guard. A claim
replaced by another owner is preserved, and the guard disarms
without sending a request. Filesystem failures propagate; they never report a successful
release. It sends `/printer/print/pause` once and polls for the same job to report
`paused`. An acknowledged request without that readback is `pause_unverified` (exit 1).
A lost response or firmware refusal still gets readback and a terminal result. Once the
PAUSE actuator has been entered, its claim is retained even if the request is refused.
An uncertain request is never resent,
including after a process restart. Inspect the claim and printer before taking any further
action. The API does not provide an atomic conditional pause; the final identity read narrows
the unavoidable read/write race.

The guard has no notification dispatcher, subscriber, temporary agent or Telegram dependency.
Run it as a finite per-job process and check its fresh status after attaching it to the
acknowledged job. Any process restart must retain the exact job ID and persistent claim
directory; it reloads the models and starts fresh evidence, including the six-frame warmup.
It must never start or resume a print. A new job needs a new explicit invocation with its
own native ID.

Labels of the U1's own detector (unisrv `camera.detect_capture`), from Snapmaker u1-klipper
`defect_detection.py` and the U1's `klippy.log`:

| label | where it comes from | raises `printer_noodle_verdict` |
|---|---|---|
| `noodle` | print-time check (~40 s); the firmware pauses on it, exception code 2 | yes |
| `residue` | print-time check when enabled; pause, code 3 | yes |
| `item` | clean-bed check at the start (`DEFECT_DETECTION_DETECT_BED`): a foreign object, "dirty bed", code 1 | yes |
| `nozzle` | in the clean-bed answer and the nozzle check; a high p means the nozzle was found clean | no ([#306](https://github.com/alex-mextner/3d-cli/issues/306)) |
| `legend_text` | in the clean-bed answer: the markings printed on the build plate | no ([#324](https://github.com/alex-mextner/3d-cli/issues/324)) |
| `extrusion_line` | in the clean-bed answer: a purge/extrusion line; the firmware ignores it | no |
| anything else | a label a later firmware may add | yes (better a question than a miss) |

## Pause without an agent

For a qualifying critical finding, `printer watch` and `printer vision` apply the configured
pause policy before delivering alerts. A subscriber's acknowledgement does not suppress this
safety action: a read-only observer cannot stop the printer itself. The watcher only calls the
adapter's native pause, never cancel, resume, G-code or start. The outcome is included in stdout,
the local event journal and subscriber delivery. It is also attached to its original alert's text and
structured data, so `vision_*` and critical-only subscriptions receive the result without changing
their filters. A receipt for that trigger also covers its outcome. Telegram remains optional.
An observer must report a confirmed pause, an unverified request or a failed attempt through
its already authorized user-facing channel even when the visual finding is a false alarm.
Registered local observers report locally. If no registered session took the outcome, the
existing Telegram route, when enabled, sends that fact before a private temporary agent;
its ACK alone is not delivery to the user. Successful notices carry a receipt so agents and
late hand-backs do not repeat them. This grants no additional messaging or printer authority.

The native pause and its verification are synchronous. Alert delivery and the next vision
cycle wait for their result; a batch from `printer watch --all` can also delay later printers in
that batch. Moonraker's default 10-second timeout applies to individual requests, and the
8-second verification interval is not an overall wall-clock deadline: an outstanding request
can finish later. Separate per-printer watch and vision services keep this wait out of other
printers' processes, but do not remove the affected printer's notification latency.

It fires only for one of these events (a single table, `QUALIFYING` in
`lib/printer_ops/auto_pause.py`), at most 10 minutes old:

| event | needs |
|---|---|
| `vision_spaghetti` | severity critical; the CLIP verifier ran (`q` is a number) and `q >= 0.3 * p`; at least one box verified >= 0.5 (the evidence bar of `printer guard`) |
| `vision_part_detached` | severity critical and not `confidence: low` |

Warnings, infos and every other kind (`printer_noodle_verdict`, camera, state, exception,
filament events) never pause. At the moment of the pause the watcher re-reads the printer: it
must be `printing`, the newest history record must be the `in_progress` job of the current file,
and the alert must not predate that job's start; otherwise it does nothing and says why.

Once per job: an exclusive claim `~/.local/state/3d-cli/guard/NAME-JOBID.json` (XDG paths apply)
is created before the request. It is the same file `printer guard` uses, so whichever of the two
tried first wins and the other skips; the claim stays whatever the outcome and nothing is retried.
The result is `paused`, `pause_unverified` (accepted, but not `paused` after 8 s) or `failed`
(both critical), and one `print.pause` line goes to the settings journal.

Policy, per printer: `watch.pause_without_agent: critical-only|off` in `printer-devices.yaml`.
Unset means `critical-only` only for a printer that is in the fleet registry with
`owner: own` and `access: full`, uses the `moonraker` adapter, and has a camera; everything else
is `off`. An explicit `critical-only` for another owner's printer, a read-only/offline one or a
non-Moonraker adapter is refused at startup (exit 2): the watcher never pauses somebody else's
printer. Set `off` to turn it off. For compatibility, an existing quiet installation with
`tg_fallback: false` and no explicit pause policy stays off. To enable protection with local
reporting only, set `pause_without_agent: critical-only` while keeping `tg_fallback: false`.

The immediate `tg` message is one short message per incident (≤ 5 lines): the worst event as the headline,
at most one `+N related: kind, kind` line, and one line about the pause — what job was paused and
how to resume (Resume on the printer's touchscreen or in Fluidd/Mainsail, `http://HOST` of the
printer), or `Watcher could NOT pause the print — check the printer.` The watcher never resumes
or cancels by itself. An unverified request says that PAUSE was requested but not confirmed.
Native action notices bypass detector-message cooldowns; ordinary later alerts of the same or
lower severity still fold into one `+N more` line
(`watch.message_cooldown_minutes`, default 10). A failed native notice retains its full text and
frame paths in a private local outbox until actual transport success. Maintenance retries it outside
that cooldown, with one extra line naming the original event time and job. This delayed message
reports a historical action, not the current printer state; an unavailable frame falls back to text.
A successful immediate notice starts the ordinary-alert cooldown; a delayed historical notice
does not hold back a fresh incident.

Each running watch or vision process owns one maintenance worker. It checks pending notices at
startup and every five minutes, without holding the camera loop or dispatcher lock during
transport. An inactive on-demand worker does not retry; the next process start reloads persisted
notices. Shutdown stops new retry attempts and waits up to the shared 30-second worker budget.
An already started transport retains its own timeout; if work is still running after the budget,
the command reports incomplete shutdown and returns a failure status. Live vision handles
SIGTERM after completing its current cycle and restores the prior handler on exit. The
synchronous physical pause decision is unchanged.

An explicit pause policy is independent of `watch.tg_fallback` and the agent acknowledgement
window. Subscribers receive the result first. A configured Telegram notice for an otherwise
unclaimed actionable outcome precedes the private temporary agent; ordinary detector alerts
retain the subscriber, temporary-agent, Telegram-fallback order. Every pause outcome is counted (`auto_pause_*` in `3d printer agent list`), emitted as
an `auto_pause` event to local output and subscribers, and recorded in
`printer-agents/NAME/events.jsonl` and the settings journal. `--dry-run` never creates a pauser.

## How it decides

1. **Frame.** The U1 has no video stream on stock firmware; `unisrv` rewrites
   `camera/monitor.jpg` about twice a second (~2 fps) while a client keeps it awake with the JSON-RPC
   `camera.start_monitor` (what Snapmaker Orca does). vision sends it once a minute through
   Moonraker's websocket. A Moonraker 500 or a truncated JPEG (the file is being rewritten) is
   retried.
2. **Spaghetti score.** Obico's open failure detector (YOLOv2, one class) runs on the CPU with
   onnxruntime: the frame is resized to 416×416, boxes with confidence > 0.08 survive greedy NMS
   (IoU 0.45), and the raw frame score `p` is the sum of their confidences. ~0.1 s per frame.
   With the camera calibration (the U1's ships with 3d-cli) boxes whose centre lies outside the
   bed volume of the current print (Z and `exclude_object` footprints from Moonraker) are
   dropped, as are boxes inside the `ignore:` polygons.
3. **Verifier.** Each of the 8 strongest boxes is cropped and scored zero-shot by OpenAI CLIP
   ViT-B/32 (failure prompts vs healthy-print prompts); the verified score is
   `q = Σ confidence × P(failure)`. Speckled or multicolour walls that Obico boxes get q near 0.
   Numbers: [printer-vision-tuning.md](../research/printer-vision-tuning.md).
4. **Trend.** Obico's published decision scheme, re-implemented, on q: an exponential moving average
   of q (span 12) minus the printer's long-term mean of q (7200 frames, so static clutter that
   always scores is cancelled), alert above 0.38 (or above 0.78, or 3.8× the print's short-term
   excess), critical when the same test passes after dividing by 1.75. The first 6 frames of a
   print never alert (Obico uses 30; on the U1 healthy frames score ≤ 0.11, so a short warm-up
   still catches a print that fails right after a resume).
5. **Classic checks.** Byte-identical or missing frames (stale camera) and mean brightness.
6. **The printer's own AI.** The U1 runs a YOLO "noodle" model on its NPU every ~40 s while
   printing and logs each verdict to klippy.log; vision tails that log over HTTP Range requests.
   Moonraker does not expose the detector itself (`camera.detect_capture` → -32601).

## Print quality (stringing, pattern loss, first layer)

Tiers (a) and (b) look for FAILURES. None of them knows stringing: the Obico model scored p 0.0 / q 0.0 on all
12 frames of the 2026-11-05 sheet job whose layers 2-4 were covered in white thread debris, so nothing was
flagged until the owner saw the part. The quality tier (`lib/vision_quality.py`, `lib/print_quality.py`,
`printer_ops/quality.py`) measures each frame in the plate region at the print's Z (`fleck_frac`: white
specks and strands; `order`: regularity of the bead pattern) and judges it against the print's OWN first
layers: the first observed frame is a comparison reference that may already contain material.
Later early frames are compared with it; above this phase the legacy judge assumes presence,
while the observation metadata remains unknown. The first 4 readings with detected material
form the quality baseline. Levels notice
< warning < severe, 2 of the last 4 readings to report one, one WARNING event with the marked frame
(`tg --photo FRAME "<russian text>"` through the dispatcher) per issue and level — a second level inside the
dispatcher's cooldown folds into its `+N more` line — and **never a pause**. When the print ends
(or another starts) `<evidence>/<printer>-<stamp>-monitor-report/` gets `report.json`, `report.md` and
`worst-frame.jpg`; one stderr line says where. It needs the camera calibration or `watch.bed.roi` for the plate
region and the print context (Z) from Moonraker. Start the supervisor at the beginning of a job: a print adopted
mid-way has no first layers to learn from. Numbers, calibration and limits:
[print-quality-monitor.md](../research/print-quality-monitor.md). The job watch
([`printer watch --job`](printer.md#print-quality-monitor)) runs the same tier on its own frames.

## Three tiers

1. **(a) cheap checks, every frame.** The pipeline above: stale/dark camera, Obico boxes + CLIP
   crop verifier, bed-change geometry.
2. **(b) a mid-size model on the whole frame, every 30 s** (`lib/vision_model.py`). OpenAI CLIP
   ViT-B/16 (MIT; fp16 ONNX, 173 MB, sha256-pinned, revision `342fdf2f67aded64d138ff074745fb4a5d2bba5f`
   of Xenova/clip-vit-base-patch16) embeds the frame squashed to 224 px and scores it against
   prompt sets (spaghetti, part detached, empty plate, healthy), or against a head you fitted with
   `fit-head`. It adds `vision_model_*` Findings next to tier (a), as warnings only. Device: the
   GPU when onnxruntime has the CUDA provider and >= 2 GiB of VRAM are free (6 ms per frame,
   +379 MiB), else the CPU (160 ms); `THREED_VISION_DEVICE=cpu|cuda|auto` or
   `watch.vision.model.device` override, and `cuda` without the provider is an error, not a silent
   CPU run. Only `spaghetti` is on by default: zero-shot has no skill on a lifted/detached part or
   an empty plate (numbers: [printer-vision.md](../research/printer-vision.md)), so those two
   classes need a fitted head or an explicit threshold.
3. **(c) the LLM look.** A Finding or event wakes the subscribed agent session or the temporary
   printer agent, which receives the frame and judges it (`3d printer subscribe`, `agent`).

GPU onnxruntime is optional and not a project dependency: `uv pip install onnxruntime-gpu
nvidia-cudnn-cu13 nvidia-cublas nvidia-cuda-runtime nvidia-curand nvidia-cufft` replaces the CPU
package in the environment that runs `3d printer vision` (use the CUDA-12 wheels with an
onnxruntime-gpu built for CUDA 12). Without it everything runs on the CPU.

## Model and licence

Tier (b)'s weights are downloaded the same way (`fetch-model --tier b`) from
`https://huggingface.co/Xenova/clip-vit-base-patch16` (revision above; OpenAI CLIP ViT-B/16, MIT,
ONNX export by Xenova/transformers.js), checked against sha256
`3e261924f7d66d04f10bb131f7f212162d9ee82199544771aa2dd318bb7e2b7b`, and cached in the same
directory. The prompt embeddings (`lib/data/vision/model_prompts.json`) are small text and ship
with 3d-cli.

The tier (a) weights are **not** part of 3d-cli (MIT). On first use they are downloaded from
`https://www.obico.io/static_pub/ml-models/model-weights-5a6b1be1fa.onnx` (202 MB) into
`~/.cache/3d-cli/vision/models/` and checked against sha256
`0a6ebd8e30dbf6a450c50f9c0a5406f04ba7eb1c99fd5996e888c78bb383b9aa`. They come from
[obico-server](https://github.com/TheSpaghettiDetective/obico-server) (AGPL-3.0; no separate
weights licence). 3d-cli's inference and decision code is its own and contains no Obico code.
Python deps: numpy, opencv-python-headless, onnxruntime (the `vision` extra; `uv sync
--all-extras`, or pulled on the fly by `uv run --with`).

## Results on real U1 footage (2026-10-14)

See [docs/research/printer-vision.md](../research/printer-vision.md) for the data set, the
numbers and the alternatives that were tried (PrintGuard, the U1 NPU model).

## The U1 camera in Fluidd

Fluidd's camera entry (Moonraker database, namespace `webcams`, "U1 Camera") points at
`/api/ingress/u1_printer/u1-camera/u1.mjpeg` (stream) and `/api/ingress/u1_printer/u1-camera/u1.jpg`
(snapshot): a Home Assistant ingress proxy that turns `monitor.jpg` into MJPEG. That URL works
only when Fluidd is opened through Home Assistant. Opened directly at `http://192.168.0.26/` the
same path hits Moonraker and answers 404, and nginx `/webcam/` answers 502 (no streamer on stock
firmware). The direct, always-working snapshot is
`http://192.168.0.26/server/files/camera/monitor.jpg`, which is what `3d printer vision` reads; it
does not depend on the Fluidd entry. To switch Fluidd to it (or back), edit the camera in Fluidd
→ Settings → Cameras, or `POST /server/webcams/post_item` with uid
`7736714c-f38d-42be-890f-eea8d44db3f5`.

## Configuration

Optional, under the device's `watch:` block in `printer-devices.yaml`:

```yaml
u1:
  adapter: moonraker
  host: 192.168.0.26
  watch:
    tg_fallback: true        # emergency only: the phone gets what no agent could take
    vision:
      camera: {kind: moonraker-monitor}            # the U1; K1 SE: {kind: mjpg-streamer, port: 8080}; see printer.md "Cameras"
      keepalive: true                              # default: on for kind moonraker-monitor only
      npu: true                                    # read the printer's own detector; default: on for moonraker-monitor only
      limits: {stale_s: 120, dark_luma: 20, npu_threshold: 0.83, npu_quiet_s: 300}   # defaults measured on the U1
      verify: true                                 # stage 2 (CLIP verifier); default on
      geometry: true                               # bed-volume mask from the camera calibration
      scene: false                                 # bed-change detectors; default off (noisy)
      ignore: [[[0.8, 0.0], [1.0, 0.0], [1.0, 0.3], [0.8, 0.3]]]  # polygons (0..1) to drop boxes in
      head: {half_mm: 30, skew_mm: 40, up_mm: 100, pad_mm: 15, above_mm: 40, grow_px: 40, band_mm: 4}  # toolhead/ROI geometry (the U1 values; needs a calibration)
      model:                       # tier (b); every key optional, a bare true/false works too
        enabled: true              # default: on when the weights are cached; false = off
        device: auto               # auto (CUDA if >= 2 GiB free) | cpu | cuda; THREED_VISION_DEVICE wins
        every_s: 30                # seconds between model runs (not per frame)
        threshold: {spaghetti: 0.5}  # per class, or one number for all; empty_bed/part_detached need one (or a head)
        confirm: 3                 # runs in a row at/above the threshold before the Finding
        clear: 2                   # runs below it before the Finding clears
        min_z: 10                  # mm; empty_bed is judged only once the print is this high (default 10)
        crop: [0.0, 0.3, 1.0, 1.0] # normalised x1,y1,x2,y2 of the bed area; default the whole frame
        head: ~/.cache/3d-cli/vision/models/tier-b-head.json   # default; from `fit-head`
```

`watch.quality` (a sibling of `vision:`, shared with `printer watch --job`) tunes the print-quality tier:
`quality: false` turns it off, `quality: {baseline_n: 4, warning_ratio: 2.0, warning_abs: 0.035, severe_ratio:
3.5, severe_abs: 0.06, warning_drop: 0.10, first_layer_order: 0.6, ...}` any `QualityConfig` field
(`printer_ops/quality.py`); a wrong key is an error naming the valid ones. The first-layer floor (`first_layer_order`, 0 = off) is on by default only for a Snapmaker U1, the camera it was calibrated on.

The block is per device, so every Moonraker printer in the fleet (U1, K1 SE, others) gets its own
camera `snapshot`, thresholds and `crop`; nothing in tier (b) is U1-specific.

## Deploying the services

**Start here:** `3d printer supervise install --all --plan`, then `--yes` — see
[Always-on supervision](printer.md#always-on-supervision): the vision unit runs only while a print does, started and
stopped by the one-shot check of the `3d-printer-ondemand@NAME` timer ([#747](https://github.com/alex-mextner/3d-cli/issues/747),
[On-demand supervision](printer.md#on-demand-supervision-747)); a stopped vision unit on an idle printer is the right state. The loop polls the printer's state itself, so a print
started from the touchscreen, Fluidd, a slicer upload, Home Assistant or a macro is supervised from its first poll; it
resets the tracker and the detached-part baseline at each print start (also after a power cycle with the same file
name) and polls a switched-off printer at most every 30 s without an alarm. The rest of this section is the
`--dry-run` trap and the deployment doctor.

`vision` and `watch` print what they would send when started with `--dry-run`; a service started that way
looks alive (a JSON verdict line every 10 s) while no event ever reaches the agent, `tg` or a subscriber. On
2026-10-22 a U1 print peeled off the plate for hours under exactly that deployment. Since
[#529](https://github.com/alex-mextner/3d-cli/issues/529) both commands **refuse to start with `--dry-run`
when stderr is the journal** (exit 2, with the fix, plus one `tg` warning an hour while the unit keeps
restarting), so a unit that still carries it fails loudly instead of holding alerts. The repo's own template
(`3d printer watch --install-service`) never had it and rejects it. Since
[#639](https://github.com/alex-mextner/3d-cli/issues/639) both units are shipped from the repo and installed for every
owned printer by `3d printer supervise install --all --yes` ([Always-on supervision](printer.md#always-on-supervision):
no `--dry-run`, `Restart=always`, linger, one watcher per printer, a heartbeat the status command and the doctor judge);
the 2026-10-22 units were hand-written. The doctor check, for units that are not restarted yet:

```bash
3d printer vision doctor            # exit 1 + FAIL lines + the fix when a running unit has --dry-run
3d printer vision doctor u1 --json  # machine-readable
```

The change it asks for (once the events are trusted), per printer with a camera:

```bash
systemctl --user edit --full 3d-printer-vision@u1.service   # delete `--dry-run` from ExecStart
systemctl --user edit --full 3d-printer-watch@u1.service    # same, or the WATCH_ARGS of its EnvironmentFile
systemctl --user daemon-reload
systemctl --user restart 3d-printer-vision@u1.service 3d-printer-watch@u1.service
3d printer vision doctor            # must exit 0
3d printer subscriptions test u1 --kind vision_part_detached --send --text 'u1: delivery check'
```

What a delivered event looks like: `subscriptions test --send` exits 0 only when a live subscriber took the
`[TEST]` event; a real alert additionally appends a line to
`~/.local/state/3d-cli/printer-agents/u1/events.jsonl` and starts/feeds the temporary agent session
`3d-printer-agent-u1` (`tmux -L 3d-printer-agent ls`); in the journal the sink lines have **no** `dry-run` prefix
(held ones read `dry-run temporary u1 agent (...)` / `dry-run subscribers ...`). When no agent can take an alert the
journal says `ALERT NOT DELIVERED TO AN AGENT (<counter>)` and the user gets the `tg` message
([delivery](printer-subscribe.md#when-nobody-can-judge)). Follow with
`journalctl --user -fu '3d-printer-vision@*' -u '3d-printer-watch@*'`. `doctor` never starts, stops or edits
a unit; it needs systemd (`unknown` without it, never a pass) and only sees user services.

## Status for Home Assistant

The live loop (not `--once`) keeps `~/.local/state/3d-cli/vision/NAME.json` current every cycle:
the printer state, the last frame's `p`, `q`, trend, luma and findings, frames scored, event
counts by kind, the last event and the camera error. 3d-api serves it as
`GET /v1/printers/NAME/vision` (scope `read`, plus `age_s`; 404 for an unknown printer or one whose
loop never ran), and the HA package generated by [`3d ha vision`](ha.md#camera-vision-for-every-fleet-printer-3d-ha-vision)
turns that into sensors for every fleet printer with a camera. The API reads the file from its own
state dir, so the vision loop and the API must share it (same user and host, or a mounted dir)
[deployment not verified]. A failed write only logs; it never stops the loop.

The file is also the liveness witness of the unit ([Liveness](printer.md#liveness)): it is written every cycle, also
while the printer is switched off, and carries `reachable`, `unreachable_since`, `last_poll_ok`, `last_frame_ts` (the
last camera frame that was grabbed), `supervising` (printing and the camera loop is fetching frames), `job`
(`{file, started}`) and `interval_s`. `3d printer supervise status` and the doctor check `printer-supervision` fail when
`ts` is older than max(90 s, 4 × `interval_s`) or, with `supervising`, `last_frame_ts` is older than 3 min. Home Assistant
only ever reads this file; nothing in the loop reads Home Assistant.

## Fleet parity

Nothing in `vision`, `guard`, `bed`, the dossier or the HA generator names a printer: the camera
comes from the printer's `watch.vision.camera` (else its model's default), the bed ROI from
`watch.bed.roi` or the model's calibration, thresholds from the device's `watch:` block.
`tests/test_fleet_vision_parity.py` iterates the fleet and fails on a U1 literal in these generic
modules (its allowlist names the few U1-specific ones) and on a camera printer without its
generated Home Assistant artifacts.

## Examples

```bash
3d printer vision u1 --once --save /tmp/u1.jpg   # one verdict + the frame
3d printer vision u1 --dry-run --verbose        # run the loop, print what would be sent
3d printer vision eval --pos ~/footage/spaghetti --neg ~/footage/healthy/*.mp4
3d printer vision eval --pos ~/footage/spaghetti --neg ~/footage/healthy/*.mp4 --model   # + tier (b)
3d printer vision fetch-model --tier b           # cache the tier (b) weights (idempotent)
3d printer vision k1se --once --model            # force tier (b) on for one verdict
THREED_VISION_DEVICE=cpu 3d printer vision u1    # keep the GPU free for something else
3d printer vision fit-head --class part_detached --pos ~/vision/detached/* --neg ~/vision/ok/*
```

## Independent OMP review and historical re-analysis

A live camera worker can ask native OMP to inspect a persistent detector disagreement
or an evidence-backed quality/model warning that has not met the existing deterministic pause criteria.
Persistent early-layer uncertainty while material is being extruded also requests review. This is a
bounded, ephemeral image analysis; it does not create another resident alert agent.
Enable it explicitly for the printer:

```yaml
watch:
  vision:
    omp_review:
      enabled: true
      model: anthropic/claude-sonnet-5-5
      timeout_seconds: 60
```

The model must be an explicitly configured vision-capable provider/model. The native
call receives one to three immutable image attachments, no model tools, no discovered
extensions, no skills/rules/context files, and project MCP configuration disabled. Native model fallback is explicitly disabled;
an unavailable configured model produces a saved failure rather than choosing another provider.
The installed OMP may still discover global MCP servers at startup; they are not
available as model tools in this call. The saved native events must show no tool
execution, successful terminal completion, the configured model, and the exact image
bytes. Model statements that it viewed an image are not used as a receipt.

Live review needs at least two distinct, fresh raw captures from the current native
job. Each capture must retain a matching native job ID, filename and start time read
both before and after acquisition, with the host acquisition timestamp between those
checks. Unknown/mismatched capture identity cannot be assigned later from a filename
or a comparison of host and printer clocks. A response is one of `CONFIRMED_FAILURE`, `UNRESOLVED`, or `CLEAR`. Only a
verified live `CONFIRMED_FAILURE` is submitted to the existing guarded automatic
pause route. That route rechecks the exact native job ID, filename and start time
before claiming the job and immediately before a pause. Frames more than 120 seconds
old, future timestamps, changed images, malformed responses, failed native calls,
unknown job identity, and historical reviews cannot qualify. A completed G-code job
is not evidence that the physical object printed successfully.

The camera loop continues while OMP runs. A per-printer process lock prevents
concurrent workers from duplicating an analysis. There are at most three analyses
per persistent incident, separated by at least 60 seconds and new distinct captures.
The budget resets only for a new native job, or after a fresh detector-clear
observation followed by a new incident. A restart or a new event key does not reset it.
Exhaustion remains explicitly `UNRESOLVED` and generates a notice and durable receipt;
it is never recorded as a healthy print. A factual but expired model decision remains
saved and can be re-reviewed on fresh frames within that budget. Actual or unknown
guarded action admission blocks same-job retries; the existing pause claim remains authoritative.

Each archive's `reviews/<request-id>/` stores immutable reviewed image copies,
`request.json`, `result.json`, `native-events.jsonl`, and `native-stderr.log`.
The request and result link the capture manifest, job context, timestamps and hashes.
Pending, failed, interrupted and unresolved reviews remain auditable. A previous
pending request without a terminal result is recorded as interrupted after its bounded
native timeout; an existing terminal result is preserved and recovery facts are written
separately. Its old result is never implicitly executed. Runtime deduplication and clear receipts live
under `$XDG_STATE_HOME/3d-cli/vision-reviews/`. Shutdown immediately disarms review
deliveries that have not already entered the guarded dispatcher; if a native run has not finished within the join budget, the live command
reports an incomplete shutdown rather than claiming completion.

### Repeat a review from saved evidence

This command is always historical and never constructs a printer adapter:

```bash
3d printer vision review /absolute/archive/job-directory \
  --model anthropic/claude-sonnet-5-5 --json
```

The source can also be `meta.jsonl` or one indexed capture manifest. It selects at
most three original indexed frames ending at that capture, verifies their hashes,
and writes a new review alongside the existing archive. `--output DIRECTORY`
chooses another durable review directory. The original captures and previous reviews
remain intact. `--context capture-context.json` adds known capture, historical job
or expected-geometry context as data; unknown context should remain explicitly unknown.

Older incidents may have only annotated screenshots. Keep that limitation explicit:

```bash
3d printer vision review \
  --annotated-frame /absolute/first-annotated.jpg \
  --annotated-frame /absolute/second-annotated.jpg \
  --printer k1se --filename M6-M16x25-cilinder-v2.gcode \
  --model anthropic/claude-sonnet-5-5 --json
```

These inputs are labelled `annotated_only`; missing raw images are never reconstructed
or claimed to exist. The model is told to inspect the underlying pixels independently
of overlays. Detector `p`, `q` and trend values are weighted internal scores, not
probabilities or percentages. A historical `CONFIRMED_FAILURE` remains a retrospective
finding and cannot pause any printer. Output gives paths to the saved request, result
and native events; progress and the private diagnostic log path go to stderr.

### Guard receipts and restart continuity

A successful alert delivery is not evidence that the printer received PAUSE.
The saved result carries the protection stage's factual admission receipt:
`known_unsent` means the guard declined before entering the native request;
`actual_or_unknown` means native PAUSE may have been entered; and
`previous_claim` means the existing once-per-job claim remains authoritative.
Only `known_unsent` permits a fresh review within the remaining incident budget.
A missing or malformed receipt is unknown and cannot authorize an automatic retry.

After a worker restart, an unresolved concern may continue only for the exact same
current native job. It uses the new observer's archive and fresh captures with
capture-time native binding; the previous result is not executed again and the
incident budget is preserved. Interrupted native analysis retains a bounded lease
until its original native timeout. A terminal result is preserved byte for byte;
recovery facts are written separately in `recovery.json`.

For an unresolved early-layer concern, an above-phase assumed presence cannot
clear the case. A detector-clear observation must contain actual measured material
presence, or a fresh validated OMP `CLEAR` may resolve it. A confirmed failure
whose guard receipt is `known_unsent` keeps the concern available for fresh review.
