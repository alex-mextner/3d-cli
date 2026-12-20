# Print-specific vision and recoverable inspection

Owner explicitly authorizes controlled movement while paused, pausing for inspection when useful, and experiments on idle K1. This supersedes the blanket no-paused-motion rule, NOT the ban on autonomous cancellation. No design approval dialogue is needed: the owner asks to implement and test.

Deliverables: (1) fresh/valid evidence temporal gating with an early corroborated warning, without weakening existing critical-pause thresholds; (2) reproducible group-isolated public/own-data benchmarks, supervised candidate fitting, synthetic corruption stress tests and separate held-out metrics; (3) Z-only inspection transaction, firmware-side resume interlock, durable recovery marker, saved parser state, positive Z offsets only and verified return. Never overwrite PAUSE_STATE or home during a paused job. A fault leaves the interlock latched. Unknown/unhomed coordinates prohibit paused movement. K1 idle homing is authorized only after inspecting its empty plate.

3D reconstruction must use calibrated projections and nondegenerate observations, report reprojection error/coverage, and never equate a sparse cloud with proven absence. Moving a head with a frame-mounted camera removes occlusion but does not itself change viewpoint. Physical accuracy cannot be guaranteed by step counters without encoders; reboot, unknown movement, lost homing and failed restoration require intervention, not an invented origin.

Candidates are evaluated on held-out prints/groups, not shuffled adjacent frames. Internet sources retain revision/license/hash. Synthetic mutations stay with their source group and are reported separately. No model is promoted based on training scores. Models/downloads are local; no private images are published.
