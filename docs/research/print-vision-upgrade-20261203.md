# Print vision upgrade — measured scope, 2026-12-03

## Runtime fixes

Exact repeats, including a loop of two cached JPEGs, no longer accumulate failure evidence.
Frames with stale/inconsistent source timestamps are rejected and explicitly reported blind.
Dark frames are rejected before detector inference and adaptive quality/geometry updates.
A warning-only fast channel requires two strong verified distinct frames in a 30-second
window. Its q threshold is a weighted score sum, NOT a probability. Existing critical-pause
thresholds remain unchanged. No autonomous cancellation/resumption was added.

## Data and training

748 downloaded public frames, 746 unique SHA-256 identities after deduplication, 89 groups:
436 images from Alex-Ultra/3d-cli-print-failure-frames (revision
3ac6790305246b7282ccd10a0f6a69f1761cdbcd, CC-BY-4.0) and 312 from
DasKunststoffZentrumSKZ/Errors_Additive_Manufacturing_Plattform_Cam (revision
ca192db90b68cd5df4f8a0adcd7dbb9c1b8699fa, dataset-card CC-BY-SA-4.0).
URLs, revision, labels and hashes are retained per image. No new private captures were uploaded.

Print/profile groups stay together; duplicate-linked groups cannot cross splits. The source
metadata contained both split-by-frame group leakage and exact cross-split duplicates;
these were repaired before fitting. Profile grouping is not proof that all near-duplicate
or related physical print runs are independent: the dataset cannot establish that completely.

The candidate is a balanced logistic classification head on frozen normalized CLIP B/32
features, not a newly trained foundation model or a complete nine-class detector. Fixed
L2=0.01, training only on 472 frames / 53 groups. Threshold chosen on 145 validation
frames / 16 groups at a target <=1% validation false-positive rate. Held-out test contains
129 frames / 20 groups, 36 with spaghetti and 93 without spaghetti (not necessarily
otherwise fault-free). No model promotion is authorized by training or validation scores.

| Frame classifier | Test TP / FN | Test FP / TN | Recall | False positives |
|---|---|---|---|---|
| Obico raw, threshold .38 | 22 / 14 | 0 / 93 | 61.1% | 0/93 |
| Obico + existing CLIP verifier, .38 | 20 / 16 | 0 / 93 | 55.6% | 0/93 |
| Learned full-frame head, validation threshold | 21 / 15 | 4 / 89 | 58.3% | 4/93 |

The candidate is NOT promoted: increased false alarms are unacceptable. Zero observed
false positives in 93 negatives is not a proven population false-positive rate of zero.
Wilson intervals, coverage/unavailable scores, per-source results and per-frame predictions
are recorded. Static photo scores are not event recall, production pause precision or false
alarms per print-hour. The temporal benchmark reports those quantities only when given
actual ordered sequences and measured exposure time; control-sequence tests are synthetic.

Measured combined baseline inference + whole-frame embedding: median 0.1715 s, p95 0.3654 s
on this workstation with two ONNX threads. This includes experiment embedding overhead,
not network/camera acquisition or the entire live alert latency.

Synthetic stress: blur, darkness, JPEG quality 20 and drawn filament curves. Each transformation
is evaluated separately, against a resized 640x360 control. These are stress fixtures, not
photorealistic evidence or real failure episodes. Outputs remain separate from headline real-
image scores. The drawn-strand head failure illustrates why a dataset score is not enough.

## Physical tests and limits

K1 idle: four positive-Z excursions (+10,+40,+80,+100 mm) and verified return of XYZ and
G-code modes; original PAUSE_STATE untouched. The first boundary test exposed rounding
above the exact 100 mm firmware limit; it refused, and return still succeeded. The corrected
wire-coordinate planner rounds toward the original floor and completed all four positions.
Transaction-aware firmware prevents a second inspection from returning another's operation.
Native RESUME, START_PRINT and below-floor movement refusal were checked on the actual K1.

Paused-job admission, wrong job/tool/offset, communication failure, stale journal and lost
homing are exercised with injected adapters and rendered real firmware templates. The U1
print was not interrupted or used for firmware changes. A real active-print pause/scan has
not yet been exercised; idle hardware success does not prove that scenario.

Calibrated sparse triangulation has synthetic metric-point, noise, reprojection, behind-camera
and insufficient-parallax tests. The live K1 camera calibration is not validated. No dense or
verified live 3D model, collision-free certification, or physical encoder guarantee is claimed.

## Open-source comparison

Obico supplies the existing detector baseline; evaluated, not merely cited.
CAXTON provides multi-head print error research and a nozzle-view data regime; its published
performance cannot be transferred directly to our wide-angle chamber cameras.
COLMAP provides sparse SfM/dense MVS reference workflows; an uncalibrated or degenerate
frame series is not trustworthy metric obstacle geometry. Argus was inspected as a detector/
telemetry integration example, not installed or independently benchmarked here.

Sources: https://github.com/TheSpaghettiDetective/obico-server ;
https://github.com/cam-cambridge/caxton ; https://colmap.github.io/tutorial.html ;
https://github.com/v3rac1ty/argus-monitor ; dataset repositories named above.

## Verification boundary

Every introduced correctness regression was observed failing before its fix. Tests cover
input admission, optics/temporal evidence, benchmark leakage/metrics, firmware transactions,
restore failure and CLI help/refusal. Full-suite execution was attempted and stopped at
an existing V4L2 ctypes _pack_/_layout_ warning treated as error under Python 3.14, first
surfacing in test_calibrate_photo_workflows. This is not a fully green repository release.
Author self-review was performed; no independent reviewer is claimed.
