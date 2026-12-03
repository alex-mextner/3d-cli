# `lib/` Architecture Map

Status: first-stage guardrail.

This map documents the current `lib/` layout and the intended package boundaries before
any broad file moves happen. The CLI depends on import-light command discovery, so the
safe first stage is to make the structure explicit, test it, and move modules later with
compatibility wrappers.

## Current Domains

### CLI / Dispatch

- `lib/cli/dispatch.py` routes `bin/3d` requests, renders structured errors, and keeps
  bootstrap / environment setup centralized.
- `lib/cli/registry.py` discovers `lib/commands/*.py` modules and reads each `COMMAND`.
- `lib/cli/env.py` owns tool discovery, install hints, and `OPENSCADPATH` export.
- `lib/cli/pyrun.py` runs heavier bundled Python tools through the selected Python tier.
- `lib/cli/vision_env.py` launches `packages/threed-vision` stages (`python -m threed_vision <stage>`) from the thin
  `3d detect|segment|recognise|...` commands; the algorithms live in the package, not in `lib/`.
- `lib/cli/paths.py` contains shared path helpers.
- `lib/cli/venv_paths.py` resolves the platform-specific venv executable paths (`.venv/bin` vs `.venv/Scripts`) shared by `env`, `pyrun`, `worktree` and the solid worker.
- `lib/cli/heavy.py` is the machine-wide heavy lock (`flock` + `systemd-run` cap), re-entrant through `THREED_HEAVY_HELD` with a bounded wait; backs `3d heavy` and every heavy run inside `3d prep` / `slicing.orca_cli`.
- `lib/cli/remote.py` builds the rsync/ssh argv and loads `~/.config/3d-cli/remote.yaml` for `3d remote`.
- `lib/cli/resources.py` sizes every worker pool and caps native thread pools
  (`THREED_MAX_WORKERS`, default `min(6, cores / 2)`); the dispatcher applies it first.
- `lib/errors.py` defines structured CLI errors and exit-code mapping.

### Commands

- `lib/commands/` is the only home for command modules.
- Each command module is import-light, exposes one module-level `COMMAND`, and delegates
  heavy work to lazy imports or `cli.pyrun`.
- Thin forwarding commands such as `multi` and `section` stay here because they are part
  of the command surface, not shared geometry code.

### Geometry / Render / Mesh

These modules are the current root-level implementation tools for model processing,
rendering, slicing support, and verification:

- `animation.py`
- `lib/geometry/axis.py`
- `arrange_pack.py`
- `collision_check.py`
- `collision_viz.py`
- `dimension_args.py`
- `dimension_check.py`
- `dimension_legend.py`
- `dimension_model.py`
- `dimension_options.py`
- `dimension_parts.py`
- `dimension_render.py`
- `fit_camera.py`
- `fit_camera_math.py`
- `fit_check.py`
- `assembly_cli.py`
- `fits.py`
- `fits_apply.py`
- `fits_registry.py`
- `calibrate_fit.py`
- `calibrate_fit_cli.py`
- `calibrate_fit_store.py`
- `fit_coupon.py`
- `fit_coupon_export.py`
- `frame_check.py`
- `gcode_resume.py`
- `gcode_labels.py`
- `gcode_overhangs.py`
- `gcode_mix_gate.py`
- `gcode_scan.py`
- `stripe_contrast.py`
- `gcode_thumbnails.py`
- `export_formats.py`
- `import_formats.py`
- `lib/geometry/mesh_metrics.py`
- `lib/geometry/mesh_deform.py` — `3d mesh deform` / `fit-silhouette` tool script; the engine lives in `lib/geometry/meshfit/` (regions, brushes, ARAP/biharmonic `deform`, `relief` fur, `retopo`, `fit`, numpy `raster`, `engine` with the keep-out gate).
- `halves_check.py`
- `mesh_check.py`
- `mesh_repair.py`
- `niche_fit.py`
- `parts.py`
- `orca_project_3mf.py`
- `packing.py`
- `printability_mesh.py`
- `render.py`
- `section_render.py`
- `standing_props.py`
- `strength.py`
- `strength_run.py`
- `usdz.py`
- `visible_faces.py`
- `video.py`

Target package: `lib/geometry/`, with subpackages only when a real boundary appears
(`rendering`, `mesh`, `collision`, `export`).

### Slicing / Print Workflow

- `lib/slicing/printing.py`
- `lib/slicing/thumbnails.py` — the layers that keep a sliced G-code from missing its thumbnails: slicer settings that ask for 48x48/96x96/300x300 (`spec_for`, Prusa flags), `finalize_*` after every slice (G-code blocks, `.3mf` plate pictures), `fix_in_place` for `printer upload|start`; `tests/test_thumbnail_guard.py` fails a slicing module that skips it.
- `lib/slicing/orca_cli.py` — the one place for Snapmaker Orca / OrcaSlicer CLI knowledge: binary discovery, the slicing copy (no `<plate>` block), headless `slice_project` under the heavy lock, failure classification and the `KNOWN_QUIRKS` catalogue behind `docs/printers/u1-orca-cli.md` (#431).
- `lib/prep/` — `3d prep` (#431): `pipeline.py` (ordered, cached steps; `cache.py`), `steps.py` (adapters), `cli.py` (flags + spec file), and one library per step: `meshfix.py` (diagnose/repair + backend interface for the public meshfix library), `orient.py`, `overhang.py`, `adapt.py` (cavity fill, 45 degree wedges), `voxel.py` (scan-converted occupancy), `fit.py` (item-table fit envelope), `stability.py`, `regions.py` (landmark boxes -> colour parts/mixes), `layers.py` (adaptive layer-height plan), `project3mf.py` (Orca project 3MF + manifest), `gcode_gates.py` / `gcode_view.py`, and the proof pack (`raster.py`, `panels.py`, `report.py`, `proof.py`). Results follow `contracts.StepResult`.
- `prep_cli.py` — entry script `3d prep` runs through `cli.pyrun` with the prep dependencies (`uv sync --extra prep`).
- `lib/colour_regions/` — `3d colour-regions` (#551, ported from the Chekhov cat phone stand): per-face surface labels -> colour groups -> conformal colour volumes. `surface.py` (`Surf`: face graph, crease strength, geodesic distance, watershed), `labels.py` (label-file contract, nearest-face transfer, island hygiene), `rules.py` (rules file: label regex -> group / assign / depth), `volume.py` (Voronoi cell of the skin -> closed PLY), `build.py` (tracks -> `regions.json` + `patches/*.ply`), `transfer.py` (`classify` by part meshes, `transfer`, `transfer-class` with island fill), `snap.py` (borders onto creases), `verify.py` (boundary-on-edge and volumes-follow-labels gates, each with a teeth test), `cli.py` (flags).
- `colour_regions_cli.py` — entry script `3d colour-regions` runs through `cli.pyrun` with the mesh dependencies (numpy, scipy, trimesh, scikit-image; pymeshlab is optional for decimation/repair).
- `lib/profiles/doctor.py` — `3d profiles doctor`: static checks of user presets (parents, layer-height limits, `.info`).
- `lib/printer_ops/` — real-printer control behind `3d printer` / `3d print-preflight`:
  adapter contract + status model (`base.py`), stdlib WebSocket client (`ws.py`),
  `moonraker.py` (Klipper/Moonraker, Snapmaker U1; also the read-only job queue and history),
  `creality.py` (Creality K1 stock firmware), `devices.py` (`printer-devices.yaml`),
  `dossier.py` / `dossier_render.py` / `webui.py` / `render.py` (`3d printers show NAME`: name
  resolution, the concurrent read-only live reads, the web UI probe, the text; `render.py` is
  the status text shared with `3d printer status`), `preflight.py` (pre-print checks),
  `bed.py` / `bed_light.py` (the bed-state config and start gate; the printer's light switched on before
  every camera frame of the bed and restored after it: Moonraker `led` / `output_pin` autodetect or
  `watch.bed.light`, `LightSession`, never while a job prints except for the job watch's frame),
  `colour_fix.py` (the CIEDE2000 slot colour tolerance and the `--fix` / `--fix-colour` rewrite of a
  G-code + project 3MF + sidecars to the loaded colour),
  `move_bounds.py` (G-code moves and arc extremes vs axis travel / printable area),
  `force_hatch.py` (the owner's Telegram hatch approval that `3d printer start --force` needs),
  `watch.py` / `watch_run.py` / `watch_sinks.py` (`3d printer watch`: detectors, streams,
  the event Dispatcher applies native protection before notification delivery; live subscribers,
  temporary agents and optional `tg` fallback carry the actual protection outcome. Detector messages
  use a per-printer cooldown; `watch.tg_fallback` is on by default), `subscriptions.py` (`3d printer subscribe`: the agent-subscription
  registry `subscriptions.yaml` and the `SubscriptionSink` every watcher adds; CLI parsing and
  commands live in `subscription_cli.py`, usage text in `subscription_help.py`), `alert_text.py`
  (shared alert rendering and mandatory reporting of native pause outcomes through an already
  authorized user-facing channel, including false visual alarms; receipts prevent duplicates),
  `auto_pause.py` (the watcher's claimed, once-per-job native pause for qualified critical findings;
  shares `guard.py`'s claim), `pause_delivery.py` (`watch.pause_without_agent`: applies that policy before
  notifications, records the outcome and attaches it to the trigger without changing its filters),
  `pause_notices.py` (persistent native pause notices and actual transport receipts; retries preserve
  the original event time, job, full text and frame paths outside detector-message cooldowns), and
  `printer_agent.py` (`3d printer agent`: the temporary per-printer omp agent in tmux for
  alerts no live subscriber took, and its handoff). The camera monitor lives in `vision.py`,
  with live cycles in `vision_cycle.py` and status output in `vision_status.py`;
  `vision_capture_job.py` binds each capture to matching native history before and after acquisition,
  while `vision_disagreement.py` and `vision_early_layer.py` track persistent uncertainty.
  `vision_protection.py` re-offers a continuing critical finding only after a confirmed unsent
  capture-binding refusal or native read failure and a distinct fresh frame of the same native job.
  `vision_evidence.py` retains selected raw/display frames before alert suppression, records capture
  metadata and supports SHA-256 checked raw-only replay. `vision_review.py` coordinates opt-in,
  bounded asynchronous OMP reviews and submits verified live decisions to the guarded dispatcher;
  `vision_review_inputs.py` selects archived inputs and native job context,
  `vision_review_contract.py` validates freshness, image hashes, native receipts and job proof,
  and `vision_review_decision.py` runs the read-only native review and constructs its decision event.
  `vision_review_cli.py` exposes historical-only `3d printer vision review`, with no printer action.
- `lib/printers_cli/` — the self-registering `3d printers <sub>` subs (`Sub` + `discover()`, like `printops/cli/`; one module per sub, `list`/`show` stay in `commands/printers.py`): `spools.py` (what is loaded where + Moonraker active-spool agreement, logic in `_spool_view.py`, which also holds the `PRINTER[/HEAD]` slot addressing), `load.py` (`load`/`unload`/`swap`, thin over `printops.cli.spool` with `--dry-run`), `filament.py` (`filament show|set` over `Adapter.set_head_filament`), `doctor.py` and `fw.py` (thin Subs over the two packages below), `_common.py` (parser, 3d-api client, fleet printer names).
- `lib/printer_doctor/` — engine of `3d printers doctor` (also `3d printer doctor`): `model.py` (Check/Verdict/Fix with risk class safe/needs-yes/manual-only), `context.py` (per-printer cached, injectable reads: Moonraker, web UI probe, systemd, 3d-api), `engine.py` (run, risk-gated `--fix`, verify by re-running the check), `registry.py` (discovers drop-in `checks/*.py`, each defining `CHECKS`), `journal.py` (settings-change record, offline-safe), `targets.py` (which printers), `render.py`; the checks live in `checks/` (reachability, Klippy, trusted_clients, Spoolman link/CORS, active spool vs PrintOps binding, camera, watch units via `printer_ops/deploy_check.py`, registry drift, ...). Reference: `docs/commands/printers-doctor.md`.
- `lib/printer_fw/` — engine of `3d printers fw` (alias `firmware`): `profiles.py` (YAML profile schema, validator, loader), `probes.py` (read-only probes), `detect.py` (state detection), `plan.py` (shortest transition path), `guards.py` (the runbooks' pitfalls as data-driven checks), `backup.py` (backup pull, manifest, freshness gate), `engine.py` (status/plan/backup/apply and every apply gate), `runner.py` (`CommandRunner` + key-only `SshRunner`; tests inject a fake), `target.py` (fleet printer to endpoint), `render.py`. The vendor profiles are data in `lib/data/firmware/*.yaml`; schema and the shipped table: `docs/printers/firmware-profiles.md`.
- `lib/slicing/head_sequence.py` — per-object, per-layer toolhead check of sliced G-code against the project 3MF's mixed-filament patterns (`slice-check --check head-sequence`; `preflight_check()` is the `head seq` gate of `print-preflight`, #103).
- `lib/slicing/mix_faces.py` — every part printed in a mixed filament (pattern or Local-Z row) of an Orca-family project 3MF shows its colour on walls: face areas by normal in bed coordinates, FAIL when the top outweighs half the walls (`3d mix check`; `preflight_check()` is the `mix face` gate of `print-preflight`, #411).
- `lib/slicing/mix_gcode_faces.py` — the `mix face` rule on a G-code alone (#419): per labelled object printed by more than one head, `;TYPE:Top surface` length × `;WIDTH:` vs `;TYPE:Outer wall` length × layer height; `preflight_check()` is the project-less fallback of the `mix face` gate (WARN).
- `lib/slicing/mix_pattern.py` — the layer rules every mix producer and checker shares (#116): the additional colour never on adjacent layers (cyclic, seam included), no colour band over the run limit, no layer over the 0.12 mm cap, measured in mm from real layer heights; `MixRules`, `analyse`, `analyse_pattern`; decoding of `mixed_filament_definitions` pattern tokens (1 = component_a, 2 = component_b, 3-9 direct).
- `lib/slicing/layer_heights.py` — Orca per-object layer height profiles (`Metadata/layer_heights_profile.txt`): a port of `generate_object_layers` to simulate the layers Orca cuts, the last-z rule check, `cap_profile` (capped over mixed zones, Lipschitz-smooth, lands on the object top), 3MF writer (`3d mix profile`).
- `lib/slicing/mix_project.py` — project-level layer lint (`3d mix check` layers/recipe/plate findings) and the capped-profile plan of `3d mix profile`.
- `lib/slicing/mix_gcode.py` — the printed layers of a G-code (heads per layer + real Z) against the layer rules (`3d mix gcode`; `preflight_check()` is the `mix layers` gate of `print-preflight`).
- `lib/slicing/mix_model.py` — the layer-mix recipe model (#116): wall colour as the linear-light mean of the layers, CIEDE2000 to a target, stripe visibility at 30 cm / 1 m, ranking and variant picks (`3d mix recipes|tester`).
- `lib/slicing/mix_target.py` — the target colour of a region of a mockup photo or render (#415): white balance on a white region (linear-light gain), per-pixel CIELAB, median; the `mix-target/1` record and the tester manifest's `target_source` (`3d mix target`, `--target-photo`); numpy/Pillow imported inside the functions.
- `mix_target_cli.py` — entry script the mix command runs through `cli.pyrun` (numpy, pillow) to read a target region and print its `mix-target/1` JSON.
- `lib/slicing/mix_card.py` — the white readout card of a mix tester (#416): fiducial/QR/paper/frame layout in card mm (the manifest's `readout`), the manifest id and the card PNG at 10 px/mm; stdlib.
- `lib/slicing/mix_readout.py` — a photo of the card → measured colour per swatch (`mix-readout/1`): fiducial rectification (`calib_rectify`), QR check against the manifest id, white balance on the paper (plane fit) or a reference swatch, Lab median per patch, annotated PNG (`3d mix readout`); cv2/numpy/Pillow imported inside the functions.
- `lib/slicing/mix_fit.py` — per-filament effective wall colours fitted to measured mixes (`mix-fit/1`, #417): least squares of Lab distance over every mix, regularised to the pure swatch; numpy/scipy imported inside the functions (`3d mix fit`).
- `lib/slicing/mix_record.py` — the `filament_color` / `mix_color` records of a readout (API body and settings-history buffer line, sha256 idempotency; stdlib; `3d mix record`).
- `lib/slicing/mix_measured.py` — measured colours replace nominal ones in recipes and testers (`filament_color` records / a fit for slots, `mix_color` records for mixes; stdlib).
- `mix_fit_cli.py` — entry script `3d mix fit` runs through `cli.pyrun` (numpy, scipy).
- `mix_readout_cli.py` — entry script the mix command runs through `cli.pyrun` (numpy, pillow, opencv-python-headless) to read a photo.
- `lib/slicing/mix_tester.py` — the U1 mix tester plate (#413): standing numbered swatches per candidate and per pure spool, a Snapmaker Orca project (settings from a probe export of the U1 system presets or a base 3MF), the `printops.mix_tester/1` manifest and the swatch-sheet PNG (`3d mix tester`).
- `lib/slicing/mix_uses.py` — the mixed filaments a project 3MF's plate prints (heads per layer or Local-Z ratio, layer height, the part's model colour from 3MF `basematerials`/`colorgroup`) and their canonical mix key given the filament id behind each head (#418); feeds `printer_ops/mix_calibration.py`, the `mix_calibration` line of `print-preflight`, and `printops/mix_gate.py` + `api/routes_mix.py` (`POST /v1/calibrations/mix-check`: current / never / expired / stale `mix_color` record per mix key, accept log).
- `lib/slicing/mix_shelf.py` — the shelf planner of `3d mix recipes|tester --shelf` (#420): loadouts of the loaded spools plus up to N unloaded Spoolman spools, ranked by the best reachable mix then by swaps, with the empty / other-material spools left out and the reason kept.
- `lib/slicing/retarget_3mf.py` — pure-stdlib retarget of an Orca-family project 3MF to another printer (machine/process/filament presets, one extruder, kept objects, Z-rotate-and-centre fit, `--set`/`--preset`, read-back validation); backs `3d retarget` (#471). `bed_fit.py` is its 2D hull + rotation fit, `orca_presets.py` finds a preset by name across the repo `profiles/` and the slicers' user/system dirs and flattens `inherits`; `lib/data/orca-setting-scopes.json` says which project keys are printer / filament keys.
- `lib/slicing/slice_warnings.py` — the slicer's warnings for one G-code (Orca-family CLI log, result.json, slice_info of a sliced 3MF) in `NAME.slice-warnings.json` with the G-code's SHA-256 and a reason per accepted warning; backs `3d slice-warnings` and the `slicer warn` gate of `print-preflight`.
- `lib/printops/` — PrintOps (epic #154) behind `3d printops` and the 3d-api service
  (`services/3d-api/`): `db.py` (SQLite + `migrations/NNNN_<slice>.sql`), `events.py`
  (append-only event log + in-process bus), `tokens.py` (bearer tokens, sha256 file),
  `spoolman.py` (Spoolman v0.27 Protocol, urllib client, extra-field registry), `client.py`
  (HTTP client for frontends), `settings.py`, `backup.py`, `deploy.py`; `api/` is the FastAPI
  app (auto-includes `routes_*.py`), `cli/` the self-registering `3d printops` subs.
  Spools (#160/#163): `spools.py` (lifecycle receive/move/load/unload/use/measure/empty/import),
  `ledger.py` (append-only usage ledger → remaining as an interval), `tares.py` (sourced
  empty-spool weight DB + per-spool tare chain), `importers.py` (`gen/plates.json` → import
  items); `datalint.py` runs every `lint_<slice>.py` data rule (`lint_spools.py`) for
  `GET /v1/lint` / `3d lint --printops`. `head_sync.py` (#400): after `load`, writes the
  printer head to show the spool (`Adapter.set_head_filament`, U1 `SET_PRINT_FILAMENT_CONFIG`)
  and puts back the current pressure-advance calibration the firmware's K reset drops; on a
  single-head Moonraker printer with `[spoolman]` (K1 SE) it also sets Moonraker's active spool
  (`Adapter.set_active_spool`) and `unload` clears it (`release_active_spool`).
  Slot reconciliation (#161): `slots.py` (read-only per-adapter slot readers: U1
  `print_task_config` + `filament_detect`, K1 SE ws runout switch), `color.py` (hex → CIELAB,
  linear-light RGB, CIEDE2000; also the preflight colour gate), `reconcile.py` (Spoolman `slot:` location bindings vs live slots, plus failed head
  writes from the event log → `anomaly` rows + `slot.mismatch` / `anomaly.*` events), `api/routes_reconcile.py` (`/v1/printers`,
  `/v1/anomalies`, background poller via router lifespan).
  Incidents (#165): `incidents.py` (structured incidents, lifecycle, rates per kg / print-hour),
  `incident_context.py` (auto-context: printer status, G-code state at the cursor via
  `gcode_resume.state_at`, slot spool → lot, drying), `exposure.py` (printing exposure per head
  from Moonraker job history / manual rows), `watch_incidents.py` (drafts from `3d printer watch`
  events), `printer_read.py` (read-only printer access: status, Moonraker GET, G-code download).
  Printer tasks (#281): `printer_tasks.py` (printer_task rows, derivation from faults / due
  rules / calibration requirements, the buffer import), `printer_task_buffer.py` (the offline
  JSONL buffer `<cli.paths.data_dir()>/printer-todo/<printer>.jsonl`), `api/routes_tasks.py`
  (`/v1/printers/{p}/tasks`, `/v1/tasks…`), `todo_cli.py` (`3d printer todo`).
- `lib/topcam/` — the top camera (#340–#343): `v4l2.py` (pure-Python V4L2 controls + mmap YUYV capture, `locked()` resets to camera defaults), `focus.py` (focus modes, software sweep), `node.py` (the Pi Zero W camera-node HTTP service; `NODE_FILES` ship to the Pi), `client.py` (usb/node backends), `frames.py` (YUYV → RGB, averaging, PNG), `registry.py` (3d-api camera-node lookup), `photo.py`/`photo_config.py`/`photo_cli.py` (`3d calibrate photo|rectify`: pose, light, capture, fleet `photo:`).
- `lib/profiles/` — slicer user presets kept in the repo `profiles/` (#180, PrintOps D10), behind `3d profiles`: `slicers.py` (OrcaSlicer / Snapmaker Orca / Bambu Studio data dirs, running check), `preset.py` (preset JSON / `.info` formats, slicer-local keys), `sync.py` (three-way repo <-> slicer sync, base snapshot, backups), `values.py` (`apply_values`, the calibration write path).

Target package: `lib/slicing/` for slicer orchestration, dry-run print planning, printer
job state, and future sender integrations.

### Project / Config / Registries

These modules model project state, user config, and local registries:

- `ai_tools.py`
- `config.py`
- `events.py`
- `extract_params.py`
- `hardware.py`
- `hf_auth.py`
- `lib/registries/inventory.py`
- `kinematics.py`
- `linting.py`
- `model_lint.py`
- `lib/registries/materials.py`
- `lib/registries/metrics.py`
- `object_model.py`
- `ollama.py`
- `opdag.py`
- `procurement.py`
- `lib/registries/printers.py`
- `lib/registries/projects.py`
- `lib/registries/openscad_libs.py` — known OpenSCAD libraries + install/uninstall into
  OpenSCAD's user library folder (backs `3d openscad libs`)
- `project.py`
- `reporting.py`
- `workspaces.py`

Target package: `lib/project/` for project/config/object-model behavior and
`lib/registries/` for materials, printers, project indexes, and metrics when those
boundaries are ready.

### Reference / Matching / Imaging

These modules support reference preprocessing, image comparison, scoring, and match-loop
orchestration:

- `backdrop_mask.py`
- `debug_overlay.py`
- `match_loop.py`
- `mask_geometry.py`
- `preprocess_reference.py`
- `proxy_align.py`
- `refmatch.py`
- `ref_measure.py`
- `perceptual_metrics.py`
- `spatial_fit_metrics.py`
- `lib/cli/imaging.py`

Target package: `lib/reference/`. `cli.imaging` may remain under `cli/` while command help
and dispatcher tests depend on it as a lightweight helper; move it only after callers can
use a compatibility import.

### Web

- `lib/web/` contains the `3d web` FastAPI/SSE/three.js application and its optional
  agent-log adapters.
- `lib/commands/web.py` remains the import-light command entry point and lazy-loads the
  optional web tier.

### Data

- `lib/data/materials.yaml`
- `lib/data/printers.yaml`
- `lib/data/fits.yaml` — the shared fit/tolerance table, read by `lib/fits.py` ([contract](../contracts/fits.md)).
- `lib/assembly/` — the assembly toolkit behind `3d assembly` (`spec` YAML schema `3d.assembly/1`, `scene`, `overlap`, `check`, `sweep`, `ergonomics`, `forces`, `viz`, `position`, `threemf`, `report`, `vec`); see [docs/commands/assembly.md](../commands/assembly.md).
- `lib/fits_sources/` — where the correction rows of `fits.resolve` come from, one drop-in module per source (`manual.py`: `3d fits corrections`; the calibration source of S2 is one more module); backs `3d fits`, `3d fit-check --fit`, `3d fit-niche --fit` ([contract](../contracts/fits.md)).
- `lib/library/` — the local model-library database (`db.py`, own `migrations/`), the action contract (`actions.py`), the typed writes/reads of makes, photos, publications and relations (`records.py`), the read-only listings and graph (`views.py`) and the table-photo capture (`capture.py`); backs `3d library`, `3d make`, `3d photo` ([contract](../contracts/library-db.md)). The LLM ranking of `3d models search --rank` lives here too: `llm.py` (config, call guards, ledger), `ranking.py` (haiku-class verdicts), `planner.py` (sonnet-class query planning), `rankstore.py` (what is saved), `rankflow.py` (the streaming pipeline), `rankcli.py` (flags and output modes) — events in [search-events.md](../contracts/search-events.md); the `omp` backend is `lib/ai/backends.py`.
- `lib/publishing/` — `3d models publish|offer` (#561, #579): `spec` (publish.yaml + file set), `licenses`, `remix` (licence rules), `source` (`--of` model.json/URL), `guard` (non-printable parts of `3d.yaml`), `plan` (per-platform plans: original/remix/make, Cults), `execute` (Thingiverse API, Cults GraphQL, agent-browser), `flow` (prepare/send + library records), `offer_run` (the publish offer and the modify hook), `offer` (mode default and bed-free message lines; light enough for the vision process), `cli` (argv).

Data files stay under `lib/data/` until a packaging pass decides whether they should move
to a dedicated resources package.

## Root `lib/*.py` Inventory

Every current root Python module is listed here so future additions are intentional:

- `ai_tools.py` — offline AI-assist prompt bundle construction.
- `animation.py` — deterministic render frame planning.
- `arrange_pack.py` — split parts into connected bodies, shelf-pack them onto bed-sized plates, write either ONE multi-plate Orca/Bambu project 3MF (default) or one print-ready 3MF per plate (the `3d arrange` backend).
- `orca_project_3mf.py` — pure-stdlib writer for a single multi-plate OrcaSlicer/Bambu project `.3mf` (OPC zip: `[Content_Types].xml`, `_rels/.rels`, `3D/3dmodel.model` with positioned build items, `Metadata/model_settings.config` with plate assignments). Format matches the real OrcaSlicer exporter `_BBS_3MF_Exporter` in `src/libslic3r/Format/bbs_3mf.cpp`; used by `arrange_pack.py`'s single mode.
- `axis.py` — compatibility wrapper re-exporting `geometry.axis`.
- `collision_check.py` — geometry / collision check implementation.
- `collision_viz.py` — geometry / collision visualization implementation.
- `config.py` — project and CLI configuration helpers.
- `convert_mesh.py` — the colour-aware conversion worker behind `3d convert` (run via `cli.pyrun`): reads any convert input through `dimension_model` (+ a pxr/usd-core reader for USDZ), splits the faces into colour groups and writes an Orca project 3MF (one object per colour, per-object extruder), a merged binary STL or a multicolour USDZ.
- `convert_plan.py` — the pure-stdlib route/collision policy of `3d convert`: format inference (extensionless outputs filled from the conversion), route legality, the auto-suffix / refuse-with-a-free-name-command contract and the staging+commit that re-checks existence at write time.
- `debug_overlay.py` — pure planning and advisory helpers for render/reference debug overlays.
- `errors.py` — structured CLI error model.
- `events.py` — append-only CLI/model workflow event store.
- `extract_params.py` — OpenSCAD parameter extraction.
- `export_formats.py` — export format registry, selector parsing, and dry-run export planning.
- `fit_camera.py` — camera fitting implementation.
- `fit_camera_math.py` — import-light camera pose and proof-status math helpers.
- `fit_check.py` — already-printed insert vs its socket: printed-size lock, per-layer clearance (manifold3d slices, shapely distances) and the open path along the insertion direction; backs `3d fit-check`.
- `fits.py` — the one fit/tolerance table (`data/fits.yaml`, schema `3d.fits/1`): fit types, aliases, printer x material x nozzle x layer corrections, `resolve()` with provenance and `fit_clearance` calibration readings.
- `assembly_cli.py` — the worker behind `3d assembly` (argument parsing, report assembly; geometry in `lib/assembly/`).
- `parts_3mf.py` — reads the `3d:role` / `3d:printable` tags of a project 3MF and guards print boundaries (`arrange`, `retarget`, `prep`) with `lib/parts.py`.
- `fits_apply.py` — pure text operations of `3d fits apply`: the OpenSCAD snippet of a resolved clearance and the idempotent rewrite of `// @fit`-marked declared clearances.
- `fits_registry.py` — bridge from a free-text printer/material name (fleet key, model, `Elegoo Rapid PLA+`) to the registries `fits.resolve` cites in its provenance.
- `gcode_resume.py` — resume a stopped multi-head Orca print above a layer (layer walk, machine state at a byte, resume header from the device's `resume:` profile, per-head retraction tracking, `--no-tower` off-bed purges); stdlib-only; backs `3d gcode-resume`. Its per-line parser (`advance`) and the streamed `state_at` (machine state at a printer's byte cursor or a layer) also give PrintOps incidents their G-code context.
- `gcode_labels.py` — the slicer's own labels in a G-code: object labels in both dialects (Klipper `EXCLUDE_OBJECT_*`, Bambu Studio `; start printing object` / `M624`…`M625` blocks named by their `; printing object` comment, `M486`, PrusaSlicer comments), layer-change markers, feature tags and line widths; stdlib-only; the one parser behind head-sequence, overhangs, visible-faces and the print-area plate section.
- `gcode_overhangs.py` — extrusion printed on nothing per object and layer of a sliced G-code (numpy/scipy raster of each layer's carrier, sparse reach/bridge/step-out tests on the pixels that stick out, layers split over forked workers); backs `3d gcode-overhangs` and the `overhangs` gate of `print-preflight`.
- `gcode_scan.py` — one streaming pass over a sliced G-code, layer by layer: per-layer Z / height / extrusion runs (type, tool, XY) handed to consumers, plus M600 pauses, tool changes, grams per tool and feature type and footer settings; the whole file is never held; numpy only.
- `stripe_contrast.py` — perceptual layer-stripe contrast of a stack of single-colour layers at their real heights: eye-blurred profile vs its period mean, worst CIEDE2000 per layer (the `stripe contrast` check of `3d gcode-mix-gate`).
- `gcode_mix_gate.py` — the multi-colour gates of `3d gcode-mix-gate`: colour volumes attributed from the part STLs (pure / mixed per layer on the layer's own outer-wall evidence / accent / thin), pause, heads and prime tower, pocket void, layer heights, footer settings, and the `--mix-teeth` / `--cavity-teeth` controls that must FAIL (a gate that cannot fail is vacuous); numpy/scipy/trimesh.
- `gcode_thumbnails.py` — printer-screen thumbnail blocks in G-code: stdlib-only check against the profile's `thumbnails` spec (48x48/96x96/300x300 PNG when it names none), Orca-format block writer, z-buffered toolpath preview render (numpy); backs `3d gcode-thumbnails`.
- `frame_check.py` — render framing checks.
- `ha_deploy.py` — `3d ha deploy`: manifest/snippet/compose/vendor checks for `integrations/homeassistant/`, plan from a host probe, backup → submodule checkout → symlinks/copies → check_config → reloads → service recreate → post-checks with rollback, HA-repo deploy PR.
- `ha_vision.py` — `3d ha vision`: generates the Home Assistant side of camera vision (vision sensors, alert frame grabber, go2rtc stream, camera proxy service, dashboard camera cards, ghost switch) for every fleet printer with a camera, from `fleet/printers.yaml`; checks the committed files for drift and missing entities.
- `ha_deploy_probe.py` — stdlib-only, read-only probe that `3d ha deploy` runs with the HA host's `python3` over ssh (git/submodule state, dest hashes, compose hashes and mounts, vendor versions, HA API/dashboard/go2rtc signals).
- `hardware.py` — local machine and toolchain capability reporting.
- `hf_auth.py` — optional Hugging Face token loading, validation, and secure storage.
- `img3d_loop.py` — closed image→3D parametric-recovery loop: generate a blockout, view-bank contour fit, monotonic boundary refine with a semantic-feature veto dispose-gate, proof-status gate, and the synthetic parametric-recovery milestone (the `3d recover-blockout` backend).
- `import_formats.py` — import wrapper generation and conversion-plan helpers.
- `inventory.py` — compatibility wrapper re-exporting `registries.inventory`.
- `kinematics.py` — project joint spec validation and deterministic summaries.
- `linting.py` — repository lint helpers.
- `model_lint.py` — OpenSCAD object-model metadata lint rules.
- `match_loop.py` — reference match-loop orchestration.
- `mask_geometry.py` — lightweight mask coverage, bounding-box, and centroid metadata.
- `materials.py` — compatibility wrapper re-exporting `registries.materials`.
- `mesh_check.py` — mesh verification implementation.
- `mesh_facts.py` — tool behind `library.analytics.measure_meshes`: measures mesh files with trimesh (bbox, volume, manifold, bodies) and prints one JSON object; run through `cli.pyrun` because the `3d` dispatcher has no trimesh (`3d models search --deep`, `3d models analyze`, #576).
- `image_thumbs.py` — tool behind `library.images.render_images`: encodes result pictures as kitty/iterm2/sixel thumbnails with Pillow and prints one JSON object; run through `cli.pyrun` when the dispatcher's Python has no Pillow (`3d models search --images`, #576).
- `mesh_repair.py` — thin adapter over the public `meshfix` library (https://github.com/alex-mextner/meshfix): `repair_mesh` / `repair_file` and the stable report keys; clones and builds the pinned tag once when it is not installed; backs `3d mesh --repair` (#432).
- `halves_check.py` — paired-halves gate: loads pairs marked in 3MF object metadata (or STL pairs), maps both halves into the assembly frame, rasterises their cut faces and compares outline, dowel holes, size and islands; backs `3d halves-check`.
- `vision_detect.py` — pixel half of `3d printer vision`: Obico ONNX spaghetti scorer (weights downloaded at runtime, sha256-pinned), `FrameScorer` (ROI/ignore masks + stage-2 verifier), brightness check, live camera loop, `record` and `eval` on recorded footage; decision logic and camera/klippy.log access live in `printer_ops/vision.py`.
- `vision_verify.py` — stage 2 of `3d printer vision`: zero-shot CLIP ViT-B/32 (ONNX, sha256-pinned) on crops of the detector's boxes → verified score q.
- `vision_model.py` — tier (b) of `3d printer vision`: CLIP ViT-B/16 (fp16 ONNX, sha256-pinned) on the whole frame every `every_s` seconds, zero-shot prompts or a fitted head → debounced `vision_model_*` Findings; device auto-detect (CUDA provider + ≥ 2 GiB free VRAM, else CPU), `THREED_VISION_DEVICE` override.
- `vision_fit.py` — `3d printer vision fit-head`: numpy ridge-logistic head for tier (b) on user-labelled frames, block cross-validation, `tier-b-head.json`.
- `calib_rectify.py` — calibration photo → rectified bed-mm image: ArUco fiducials (DICT_4X4_50), homography, external scale reference (`3d calibrate photo|rectify`, #342).
- `calib_underlay_map.py` — the bare underlay of a rectified plate photo as the first-layer map: per-cell brightness/texture, uniformity, bed-tilt/z-offset hints (`3d calibrate underlay-map`, #320).
- `calibrate_fit.py` — logic of `3d calibrate fit` (#573): the coupon plan (ladders, bed fit, print time, readout per ladder), the result reader (`--result step=N`/words/`--measured` caliper numbers → readings → the gap to trust with ties, non-monotonic and all-fused handling) and the per-printer x material MISSING/STALE/PARTIAL check.
- `calibrate_fit_cli.py` — the `3d calibrate fit plan|gen|quick|read|record|check` front end (argparse + printing only, stdlib-only at import; forwarded from `commands/calibrate.py`).
- `calibrate_fit_store.py` — where `fit_clearance` calibration records live: 3d-api (`/v1/calibrations`, kind `fit_clearance`) plus the offline settings-history JSONL buffer; turns records into `fits.Correction` rows for `fits_sources/calibration.py`.
- `fit_coupon.py` — the quick fit coupon: six 7-step ladders (sliding/tight/press holes, sliding/snap/press slots) stepped around the fit table, OpenSCAD source and bed layout, raised 1 mm-stroke step digits, print-time estimate.
- `fit_coupon_export.py` — writes the coupon as OpenSCAD, STL, 3MF (stdlib zip writer, bed coordinates) and a JSON map; renders with OpenSCAD.
- `vision_detach.py` — tier-a detached-part check for `3d printer vision` (`vision_part_detached`): bare build plate in the near wall band of a part's footprint prism, from the camera calibration; see `docs/research/printer-vision-detached-part.md`.
- `vision_geometry.py` — printer camera model (pinhole/fisheye), bed/volume/silhouette masks at the current Z, calibration fit CLI; the U1 calibration ships in `lib/data/vision/`.
- `vision_ghost.py` — 3D ghost of the rest of a print over a printer camera frame: collects a job's walls from one G-code pass, paints them through a `vision_geometry` camera into a sparse per-frame blend table (used by the U1 camera proxy).
- `vision_scene.py` — opt-in bed-change detectors for `3d printer vision --scene` (foreign object, moved part, no growth).
- `bed_state.py` — pixel half of the printer bed state (#303): empty-bed references per Z, robust photometric difference in the bed ROI, clear/occupied + plate classifier (`occupied_confident`: the start gate FAILs only on a confident find), change-gated monitor loop (`3d printer bed`, the `3d printer watch` child); the printer's light is on for every frame of `check` / `status` / `reference --capture` (`printer_ops/bed_light.py`); config, events, start gate and clear ack live in `printer_ops/bed.py`.
- `bed_norm.py` — the lighting-normalised evidence channel of the bed verdict (#723): brightness mismatch of the frame against the reference (dark/middle/bright quantiles of the bed ROI, or a known light-state difference) and the local-texture difference (luminance over its neighbourhood spread, invariant to gain/offset/gamma) a pixel needs in addition to the colour difference when the light differs; `bed_state.py` wires it (`_under_light_change`). Numpy + OpenCV.
- `printer_ops/bed_override.py` — the owner's recorded word that the bed is empty (#723): `bed check --assume-empty WHY` writes `assume-empty-<ts>.json` (evidence dir) and `NAME.assumed.json` (state dir: ts, why, ttl, job_marker = Moonraker's newest history job + print_stats.filename); `honoured` is what the preflight `bed` line reads (ttl, no new job, never a printing printer or a missing plate). Stdlib only.
- `bed_calibrate.py` — `3d printer bed calibrate NAME` (#723): how much of the plate the camera sees at each Z for a printer without a camera calibration — the guarded Z-only grid (`bed_view.excursion`: lock, displaced-Z marker, restore in a `finally`), one lit frame per Z, the plate followed from its outline in the empty-bed reference / `watch.bed.plate_mask` by chained ECC affine transforms (visible share of the moving polygon per Z; a plate that cannot be followed ends the chain, the Zs are not invented), stored in `calibration.json` that `bed_state.z_match` reads (`watch.bed.views` overrides). Numpy + OpenCV.
- `bed_refs.py` — which empty-bed reference stands for a frame (#723): the identity (kind, plate type `watch.bed.plate`, light state on/off/unknown, Z) and file names, the preference order (same plate and light first, another light state a marked fallback), the age and staleness (`watch.bed.reference_max_age_days`), the `JudgeContext` a verdict is made in, whether a verdict may become the reference (`refresh_refusal`), and the journal `NAME.refs.log`. Stdlib only.
- `bed_refresh.py` — `3d printer bed reference NAME --refresh [--assume-empty WHY]` and `watch.bed.auto_reference` (#723): the bed check's flow (best view, light on, bed back) whose confident clear frame replaces the stale reference, the owner's word as the alternative, the journal; numpy + OpenCV via `bed_state.py`.
- `bed_view.py` — the auto view of the printer bed (#303 follow-up): pure picker of the best inspection Z (share of the plate in the camera frame, reference at that Z, clearance floor, axis ceiling), the guarded Z-only move + judge + restore flow `bed_state.py status` runs (`watch.bed.auto_view`). Stdlib only; the pixels stay in `bed_state.py`.
- `bed_photo.py` — the table photo of a finished print (#579): plan a lift of the bed to a viewing Z (`--lift MM` or `auto` from the camera calibration, within `bed_view.move_limits`), `bed_view.guarded_z_move`, a fresh camera frame, restore in a `finally`; dry run by default. Backs `3d photo capture`; the camera/printer are injected so tests never touch a printer.
- `bed_part.py` — the pixel half of `3d printer watch NAME --job` (#723): the changed share of the plate region against the job's empty-plate baseline (homography-warped to the current Z with a camera calibration; without one the plate is FOLLOWED on the picture — a chained ECC affine transform saved with every healthy footprint, `--track`/`--save-track`, so the baseline survives the bed's drift), and how much of the part's learnt footprint is still changed / how much changed beyond it; `blind` (never "gone") when the plate is out of view, cannot be followed, or the baseline cannot stand. Stateless, read-only; decisions live in `printer_ops/jobwatch.py`.
- `print_quality.py` — the pixel half of the print-quality monitor (#733): in the plate region of a frame (640 px wide) `fleck_frac` (small bright NEUTRAL specks and strands — the top-hat of the minimum colour channel — i.e. stringing debris), `order` (energy-weighted structure-tensor coherence: how regular the bead pattern is) and `luma`; `blind` when the plate is out of view. Stateless, read-only; run by `printer_ops/jobwatch_quality.py` as a subprocess and imported by `vision_quality.py`. Decisions live in `printer_ops/quality.py`; calibration in `docs/research/print-quality-monitor.md`.
- `vision_quality.py` — the print-quality tier of `3d printer vision` (#733): `QualityTier` measures each frame (`print_quality.py`), judges it with `printer_ops/quality.py` against the print's own first layers and returns `Finding`s (`quality_<issue>_<level>`, warning/severe -> a WARNING event with the marked frame, notice -> info; never critical, never a pause); `--once` reports the absolute verdict of one frame; writes the per-print monitoring report when the print ends.
- `lib/geometry/mesh_metrics.py` — pinned-convention 3D shape metrics (Chamfer, F-score@tau, Hausdorff, normal consistency, volumetric IoU) between two meshes; backs `3d metrics geometry`.
- `perceptual_metrics.py` — perceptual/semantic image metrics (PSNR, LPIPS, CLIP-sim) with explicit senses and graceful degradation; backs `3d metrics perceptual`.
- `metrics.py` — compatibility wrapper re-exporting `registries.metrics`.
- `object_model.py` — semantic object-model structures.
- `ollama.py` — local Ollama endpoint validation and dry-run request planning.
- `opdag.py` — operation graph validation, dependency ordering, and query helpers.
- `niche_fit.py` — cavity/niche clearance math and parametric insert `.scad` emission; its `--fit` types resolve through `fits_sources.resolve` (the shared table, printer/material corrections).
- `parts.py` — shared part contract: roles (`printed|vitamin|reference|stand_in`), the `assert_printable` print guardrail, 3MF role tags and the stable per-part palette/legend.
- `packing.py` — deterministic 2D print-bed layout planning helpers.
- `printing.py` — compatibility wrapper re-exporting `slicing.printing`.
- `preprocess_reference.py` — reference image preprocessing.
- `printability_mesh.py` — printability mesh checks.
- `visible_faces.py` — visible-face gate: per-layer unsupported pieces on a declared visible half-space of the unioned part (manifold3d), and Support moves / sagging islands in the sliced G-code (scipy raster); bridges inside declared openings allowed up to a span.
- `procurement.py` — deterministic local BOM and inventory purchase-plan helpers.
- `proxy_align.py` — generated proxy mesh to CAD mesh alignment and proof artifacts.
- `printers.py` — compatibility wrapper re-exporting `registries.printers`.
- `project.py` — project model and discovery.
- `projects_registry.py` — compatibility wrapper re-exporting `registries.projects`.
- `reporting.py` — deterministic gate and metric artifact report composition.
- `solid_conversion.py` — local faceted STL-to-B-rep construction, geometry checks and STEP readback.
- `solid_job.py` — bounded geometry worker invocation and acknowledged no-clobber STEP publication.
- `solid_artifacts.py` — staging cleanup with warnings that cannot reverse a committed result.
- `qymcad_tools.py` — explicit external QymCAD discovery and startup diagnostics.
- `workspaces.py` — web dashboard workspace metadata registry.
- `dimension_args.py` — the stdlib-only option grammar of `3d dimension` (`--bed`, `--dim`, `--width`, `--part`, `-D`), shared by the command and the renderer.
- `dimension_check.py` — the legibility gate of dimensioned renders (`3d dimension --check`): sidecar + pixel checks of every label.
- `dimension_legend.py` — the colour -> part legend strip under a multi-part render (`3d dimension`).
- `dimension_model.py` — reads 3MF (stdlib zipfile + ElementTree, no lxml), OBJ+MTL, `.scad` (via openscad's coloured 3MF) and STL into raw geometry with its colour groups (`3d dimension`).
- `dimension_options.py` — `--up` reorientation and the groups of separated parts behind `--overall auto` (`3d dimension`).
- `dimension_parts.py` — names the parts of a model, resolves one distinct colour per part (authored colour, else the `parts.py` palette; stand-ins muted) and builds the mesh to paint (`3d dimension`).
- `dimension_render.py` — shaded top/front/side/iso renders with mm dimension arrows, per-part colours + legend and the `.dims.json` sidecar (`3d dimension`).
- `backdrop_mask.py` — subject mask of a studio render: everything that is not the smooth neutral backdrop connected to the frame border (`3d preprocess --backdrop`; numpy + scipy).
- `refmatch.py` — image/reference matching helpers.
- `ref_measure.py` — `3d measure-ref`: the same feature shape (an eye opening with iris / pupil, a nostril ...) measured on a reference image and on a render (corner line, aspect, tilt, extents, lid cover), delta gate.
- `render.py` — OpenSCAD single-view and multi-angle render implementation.
- `section_render.py` — engineering cross-sections (`3d section`, `3d render --section`): mesh-level cut, violet 45-degree hatched cut faces, per-part colours, legend.
- `spatial_fit_metrics.py` — contour-first camera-fit diagnostics and warning metrics.
- `standing_props.py` — snap-off props for a part printed standing (the `3d props` backend): per-station back profile from manifold3d slices, sloped ribs with a straight inner edge behind the hindmost back point, tabs, foot strip, keep-out of the part dilated by the gap, height/base stability ratio; reads STL/3MF (core + production components, Orca part extruders) and writes a 3MF with the props as an extra part of the object.
- `strength.py` — `3d strength` request, argv parsing, `3d.strength/2` verdict rules and text report (stdlib only; imported by the command at `3d help` time).
- `strength_run.py` — the solver tool `3d strength` execs through `cli.pyrun` (numpy, scipy, trimesh, manifold3d, scikit-fem, pytetwild): parse, `structural.run.analyze`, print, exit code.
- `lib/structural/` — the solver behind `3d strength` (#575): `beams`/`hooks` (closed forms, pure `math`), `fdm` (transversely isotropic card, directional allowables, in-plane / across-layer failure indices), `orientation` (build axis from a flag, 3MF transform or the mesh), `model` (bodies, mates -> contacts, `3d.yaml` loads, fixtures), `mesh` (fTetWild sizing and tet meshing), `fea` (scikit-fem P1/P2 assembly, tied / frictionless node-to-surface contact, direct solve, vertex stress recovery), `section` (mesh cross-sections for the beam path), `viz` (stress PNG), `run` / `fea_run` (orchestration and the `3d.strength/2` result). The library choice and timings are in `docs/notes/2026-10-24-strength-solver-evaluation.md`.
- `usdz.py` — USDZ export helpers.
- `video.py` — video turntable and progress-frame planning / encoding helpers.

Adding a new root `lib/*.py` file should be rare. Prefer a domain package. If a root file
is needed as a compatibility shim, document it in this inventory and keep it import-light.

Root compatibility wrappers currently allowed during the staged migration:

- `axis.py` → `geometry.axis`
- `inventory.py` → `registries.inventory`
- `materials.py` → `registries.materials`
- `metrics.py` → `registries.metrics`
- `printers.py` → `registries.printers`
- `printing.py` → `slicing.printing`
- `projects_registry.py` → `registries.projects`

## Staged Migration Plan

1. Keep `bin/3d`, `cli.dispatch`, and `cli.registry` stable. Command discovery must
   continue to glob only `lib/commands/*.py`.
2. Create one target package at a time, starting with the least coupled domain. Move the
   implementation module into that package and leave a root `lib/<name>.py` compatibility
   wrapper that re-exports the public API.
3. Keep compatibility wrappers stdlib-only where possible. If a wrapper must import the
   moved implementation, the moved implementation must be no heavier than the original
   module and must not affect command import-light guarantees.
4. Update internal imports gradually from the root module to the package path. Do not
   update command modules in a way that imports heavy dependencies at module top level.
5. Once tests and downstream callers no longer use a wrapper, remove that wrapper in a
   separate atomic change and update this map in the same commit.
6. After each package migration, run command smoke tests and import-light tests before
   broader verification.

## First-Stage Cleanup Decision

No implementation files are moved in this stage. The current root modules are widely
referenced by command modules, tests, and web code, so a broad move would create noisy
import churn and raise the risk of violating the command discovery contract. This stage
adds the map and tests that enforce the intended structure before the next migration step.
