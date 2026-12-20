# Continuation of print-vision upgrade, 2026-12-04
Recovered committed source 50840792; installed runtime remained at a4e6b78f's files.
Current U1 and K1 standby/unhomed; no running print is interrupted.
Plan: verify inherited implementation, repair regression blockers, inspect safe K1 operation,
complete quantitative multiview diagnostics, deploy only verified pipeline (not rejected learned head),
verify services and record limitations. Preserve unrelated AGENTS.md edits.
Baseline: 176 passed, 1 skipped in targeted CV/motion/geometry checks.
V4L2 strict-warning test RED: implicit packed layout deprecation. Preserve exact 44-byte kernel ABI.

Current physical K1 scan: four positive offsets, exact firmware XYZ/E and modal return, no heaters.
Offline image pipeline added: calibrated triangulation + PLY, explicit no-calibration refusal to invent depth.
Live K1: 195 common tracks, 187 stationary (chamber), eight moving; not a trusted dense bed model.
Full gate: stopped after failure, 4440 passed/5 skipped/1 failed in 1264.57 s. Failure: test_match_drives_the_mock_backend_end_to_end (120 s timeout in unrelated CAD matching). Full mypy: 1323 files passed.
Ruling: keep runtime deployment bounded to verified vision changes; do not call the whole repository green.
Final focused regression before fixture-warning cleanup: 269 passed/1 skipped; two test-only ABI-clone warnings addressed by preserving _layout_ as well as _pack_.
Independent review: three source-review roles, one model, reported four concrete families.
Fixed with RED/GREEN: G-code versus toolhead Z, malformed mappings/YAML, relative paths,
and exact-buffer provenance hashes. No claim of a second clean independent review.
Live new finding: idle K1 one-shot incorrectly reports quality_stringing_warning. Five RED
cases established missing-job and stale-job context failures. Stateless idle preview and
no-job quality admission fix passed; real corrected K1 returns findings=[], quality not_applicable.
Latest targeted affected regression: 146 passed, one skipped; full lib/tests typing passed.
