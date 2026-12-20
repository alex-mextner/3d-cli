# Evidence-based bed inspection

The owner asked to investigate U1's false dirty-bed pause, continue the current job, and improve bed detection using multiple frames / viewpoints. Job 0000A8 was explicitly resumed only after inspection; its first layer is now running. Do not interrupt it for development.

## Approach and boundaries
A single network-classifier label is not physical evidence. Add an explicit `3d printer bed inspect` workflow: at least three fresh illuminated frames, exact printer telemetry before and after each image, existing validated-reference classification, and conservative agreement. A frame with unhomed Z, active job, darkness, stale camera, poor view, moving/occluding head, or invalid reference cannot establish an empty bed. Raw images and JSON are durable diagnostics, never replacement reference images.

Alternatives considered: lowering native detector sensitivity hides real obstacles; disabling it is rejected. Full photogrammetric reconstruction requires calibrated, nondegenerate viewpoints and textured correspondences, not just repeated head movement. The chosen implementation provides stationary diagnostics during a pause/print and an explicit idle-only multi-height scan using existing guarded motion. It reports reconstruction as not performed; no synthetic model is called proof of absence.

Optional height scans must be dry-run by default and explicitly authorized with --yes, with an explicit upper bound on part height, homed axes, clear motion queue and existing safe move/restore code. Every camera read is bracketed by telemetry. Paused/printing devices never get inspection moves; no homing, XY sweep, resume, cancel or new baseline. Lost restoration is reported, never hidden.

A near-full-frame native `item` alarm remains a warning, but is described as unverified/suspicious and requiring inspection rather than a confirmed physical object. This does not override native protection.

## Completion: automatic pause diagnostics

The generic watcher collects a stationary three-frame evidence bundle on the native
dirty-bed alarm. A separate bounded worker preserves normal alert delivery. The
exact native paused file is rechecked in the child; mismatches refuse without light
or camera actions. Evidence is diagnostic only, and never relaxes the printer's
native protection. A dry-run, disabled bed monitor, or non-writable device does not
attach the collector. The active print is never stopped for baseline generation.
