# Bed Inspection Series Implementation Plan

> Execute inline with superpowers:executing-plans and test-driven-development.

**Goal:** Deliver an auditable multi-frame bed check without automatic physical decisions.
**Architecture:** Pure evidence consensus + capture orchestration + existing printer bed CLI routing. Reuse LightSession, reference_conditions and bed_photo for established safety semantics.
**Tech Stack:** Python, pytest, Pillow/OpenCV already installed; no new dependencies.
**Spec:** docs/superpowers/specs/2026-12-03-bed-inspection-series-design.md

## Global Constraints
No cancellation, no auto-resume, no inspection movement during paused/printing. No publishing references. Tests use only fakes. No commits requested; isolate changes and selectively install tested files without touching AGENTS.md.

## Review Focus
Duplicate/stale frames; synthetic Z; state/job race during exposure; failed restore; unknown refs/light/parking must not turn into clear.

### Task 1: Conservative evidence consensus and alarm wording
Files: lib/printer_ops/bed_inspection.py, tests/test_bed_inspection.py, lib/printer_ops/vision.py, tests/test_printer_vision.py.
- [ ] Tests first: three unique trustworthy clear frames pass; duplicate, invalid, conflict, stale, active, unhomed or missing data remain unknown; two agreeing occupied findings may support occupied only with valid capture conditions; near-full-frame native item stays warning with explicit uncertainty.
- [ ] Run RED, implement pure functions, run GREEN and existing vision tests.

### Task 2: Inspect CLI with raw frame/telemetry report and optional guarded idle scan
Files: lib/bed_inspect.py, lib/commands/printer.py, lib/bed_state.py (help only), docs/commands/printer.md, tests/test_bed_inspect.py, tests/e2e/test_bed_inspect_workflows.py.
- [ ] Tests first: stationary capture never moves; idle height scans default dry-run; paused scans refuse; saves frame metadata and originals; camera failure/restore failure cannot report clear; CLI --help and offline --report workflow.
- [ ] Implement capture (3 frames default, max 9; 1 second interval), per-exposure state + light checks, exclusive output directory, report.json and contact-sheet.jpg; reuse bed_photo for height scans and validate all scan heights before first movement.
- [ ] Classify using existing reference bank only when capture conditions permit; unknown never becomes clear by voting. Active captures diagnostic-only. No motion from report evaluation.

### Task 3: Verification and installation
- [ ] Focused regression tests + ruff + mypy; run project test gate and record exact failures/blockers.
- [ ] Review diff for no physical side effects in tests and no bypasses.
- [ ] Selectively install tested modules/help/docs, preserve user changes; run live stationary inspection and verify current print layer/state.
