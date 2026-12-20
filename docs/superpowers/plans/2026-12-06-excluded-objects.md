# Excluded objects implementation plan

Goal: ignore owner-skipped objects in presence/quality expectations, not the active objects or hazards outside them. No printer motion, resume, cancel, commits or public publication.

- [ ] Read firmware objects and excluded_objects together; exact-name matching and conservative malformed-data handling.
- [ ] Reset stale tracking on selection changes; project excluded polygons, preserve overlapping active objects.
- [ ] Apply to continuous vision and jobwatch footprint comparisons. Keep thermal/runout/global debris protection.
- [ ] Tests: actual U1 payload, none/some/all excluded, wrong names, selection change, next job, active missing and stray debris.
- [ ] Private labelled incident: owner photo/hash and timestamped telemetry, separate detachment and intentional exclusion. No claim of retraining.
- [ ] Run tests, hash-checked deployment, restart observation worker only, inspect fresh live selection.
