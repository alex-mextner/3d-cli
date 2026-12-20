# U1 care and camera incident repairs

Goal: preserve the paused print, explain the two camera failures, replace wrong glue reminders for the current textured-PEI PLA/TPU workflow with honest cleaning reminders.

Design: explicit per-printer plate/material policy; separate washed-at and owner-reported-recent state; no fabricated cleaning date. Hook into existing upload/start and alert pathways. Camera learning is not blindness. Warn when first layers are unverified or actual blindness persists; never treat either as disappearance. Require consecutive disappearance readings, keeping alerts for inconclusive loss and all thermal/filament safety signals.

Constraints: no cancel, resume, home or axis motion; no occupied-bed baseline; no commits; preserve other work in dirty main checkout. Snapmaker official textured plate guidance: PLA and TPU need no glue. Other plates/materials keep their existing policy.

- [ ] Reproduce first-layer blind label and mixed partial/gone pause with tests.
- [ ] Implement explicit learning/coverage notices and conservative consecutive confirmation; run regression tests.
- [ ] Write cleaning-policy tests before implementation, including uncertain recent wash, plate/material exceptions and unchanged K1 glue behavior.
- [ ] Implement plate-care CLI + upload/start/Telegram hooks.
- [ ] Inspect exact G-code first-layer settings and executed paths; preserve photo/log evidence.
- [ ] Deploy only hash-checked modified files after tests; update owner requirements and current incident.
