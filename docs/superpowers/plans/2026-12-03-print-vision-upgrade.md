# Print Vision Upgrade Implementation Plan

Spec: docs/superpowers/specs/2026-12-03-print-vision-upgrade.md

- [ ] Regression tests: repeated/dark frames cannot manufacture print-failure evidence; two strong distinct verified frames yield a warning before the slow tracker, never a new autonomous pause.
- [ ] Benchmark primitives: split/group/hash admission, confusion matrices, Wilson uncertainty, validation-only thresholds, missed-event/delay/false-alarm-hour accounting; train candidate and run real-public and synthetic stress evaluation.
- [ ] Motion: firmware transaction and interlock plus driver; forbid negative excursion, active printing, lost coordinates, changed job/tool/offset; persist state before moving and verify return. Simulate faults first, exercise idle K1 after code tests.
- [ ] Sparse reconstruction: test calibrated triangulation and degeneracy/reprojection/cheirality rejection; only reconstruct live images when calibration/coverage allow it.
- [ ] Verify relevant regression, lint/type checks and documented full-suite failures; selectively install only validated changes without disturbing the U1 job or unrelated AGENTS edits.
