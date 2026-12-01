# Reference capture conditions

Owner: accept a reference only with light, a visible empty plate and the head parked away. Keep the approved print uploaded for manual panel start. Do not start, home, move or cancel a real printer for this work.

Design: enforce reference admission in the shared store and reference assessment. Require explicit empty-plate provenance, light readback, a well-visible unobstructed image, and idle/homed stationary head telemetry at a configured, visually verified parking pose. No guessed parking coordinates and no automatic XY travel. Missing configuration/evidence refuses capture, leaving existing references unchanged. Saved JPEG imports cannot fabricate telemetry. Multiple-height captures validate every frame before publishing any. Reference checking cannot upgrade historical missing telemetry.

The owner can confirm physical emptiness; pixels alone cannot prove it. Parking configuration must be established with a real photo before use. This task sends no printer motion and records no fictitious empty-bed acknowledgement.

Plan:
- [ ] Red tests for unproven capture, insufficient view, obstructed/flat image, unverified light and parking.
- [ ] Shared admission check and read-only before/after telemetry; wire single, best-view, multi-height and refresh paths.
- [ ] Require explicit --confirm-empty for capture; preserve check/reset scope and keep invalid captures out of trusted bank.
- [ ] Focused tests and CLI rejection tests; document exact command/configuration and limitations.
- [ ] Commit and deploy verified changes; preserve unrelated changes.
- [x] Read back approved charging-shelf G-code from U1; size and SHA-256 match.
- [ ] Persist upload-by-default instructions in garage-band and the shared printer skill.

Review follow-up: reproduce and fix queued-motion acceptance using toolhead schedule time, idle_timeout state and motion_report live position/velocities. These are firmware estimates, not encoder proof. Add a capture/check regression for a validated views table without a camera model. Original reviewer findings and red/green logs remain in ~/.local/state/3d-cli/reference-conditions-*.log. No real printer movement or reference capture is authorized by this verification run.
