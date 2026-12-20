# AGENTS.md — `3d-cli`

Instructions for AI agents (and humans) working in this repository. English only.

> **Portable dev rules live in the global agent-tools skills:**
> github.com/alex-mextner/agent-tools (`skills/universal/` + `skills/by-type/cli`).
> They cover the stack-agnostic discipline this file used to spell out at length — atomic
> commits, push-regularly, AI review before commit, dead-code investigation, visual-proof
> cycle, GAN critic loop, and the CLI-shaped skills `self-registering-commands`,
> `lazy-heavy-imports`, `structured-exit-codes`, `help-docs-sync`, `idempotent-bootstrap`.
> This file keeps only what is **specific to `3d-cli`**: its command-authoring contract,
> the OpenSCAD/render/section toolchain, the proof bar for fit-camera/match work, the exact
> test gate, and the project's command surface. Read both.

## What this is

`3d` is a scriptable, AI-assisted CLI for the whole 3D FDM lifecycle — modeling,
verification, matching, animation, simulation, conversion, slicing, and print monitoring.
The entry point
is `bin/3d` — a **thin typed Python dispatcher** that discovers self-registering command
modules from `lib/commands/<name>.py`. Heavy python tools (render/mesh/collision/…) live
in `lib/*.py` and run through `cli.pyrun`.

## Adding a command (the command-authoring contract)

> The patterns behind this contract are the global skills `cli/self-registering-commands`,
> `cli/lazy-heavy-imports`, `cli/structured-exit-codes`. Below is `3d-cli`'s concrete instance.

A command is ONE module `lib/commands/<name>.py` that defines a module-level `COMMAND`:

```python
from __future__ import annotations
from cli.registry import Command

def run(argv: list[str]) -> int:    # argv = everything after the subcommand name
    ...                              # do the work; return a process exit code
    return 0

COMMAND = Command(
    name="mything",
    group="GEOMETRY & EXPORT",       # which `3d help` section it appears under
    summary="one-line help in `3d help`",
    usage="mything <file> [options]",
    run=run,
    aliases=("mt",),                  # optional
)
```

Discovery globs `lib/commands/*.py`, imports each, reads `COMMAND`. **Adding a command
requires ZERO edits to `bin/3d` or any shared file** — just the new module.

HARD RULES for command modules (enforced by `tests/test_imports.py`):
- **Stdlib-only + import-light at module top level.** Discovery imports EVERY command on
  EVERY `3d` invocation, so a top-level `import trimesh`/`numpy`/`cv2` would slow/break
  ALL commands and defeat the offline `3d help`/`render` guarantee. Reach heavy deps and
  external binaries (openscad/magick/slicer) via subprocess (`cli.pyrun.exec_tool` /
  `run_tool`) or a LAZY import inside `run()` — never at the top.
- **Raise structured errors, don't `sys.exit` with ad-hoc strings.** Use `lib/errors.py`:
  `MissingDependency` (exit 127), `InvalidArgument`/`UsageError`/`InputNotFound` (exit 2),
  `GateFailure` (exit 1). Every NEW error you write MUST use these — they carry WHAT/WHY,
  the remediation, the accepted values, and the install command. The dispatcher renders
  them (no bare traceback) and maps the exit code.
- **`--help`/no-args print usage** and return 0 / 1 respectively.

Aliases: declare `aliases=(...)` (e.g. `check` aliases `acceptance`), OR write a tiny
dedicated module whose `run()` reshapes argv and calls the target's `run` (e.g.
`commands/multi.py` → `commands.render.run([file, "--multi", ...])`). Both are fine.

Shared support modules: `cli/registry.py` (the registry), `cli/dispatch.py` (routing +
error rendering), `cli/env.py` (tool discovery, OS/install table, bootstrap),
`cli/pyrun.py` (run a `lib/*.py` tool with its deps), `cli/imaging.py` (ImageMagick
orchestration + the pure score math).

## Testing

```bash
dev run test              # FULL gate: ruff, shellcheck, pytest (whole suite), then mypy — all must pass
dev run test -- -k errors  # forward args to pytest
dev run test -- --fast    # FAST gate (what pre-commit runs): pytest limited to the changed files' tests
```

**Fast vs full.** The pre-commit hook runs the fast gate: ruff, shellcheck and mypy in full,
but pytest only on the test files the staged and unstaged changes can affect —
`tests/run_gate.py` maps each changed `lib/` module to `tests/test_<module>.py`,
`tests/test_<package>_<module>.py`, `tests/e2e/test_<module>_workflows.py` and every test that
imports it (directly, via `importlib.import_module("…")`, or through a `tests/` helper such as
`*_fixtures.py`; a renamed module counts under its old and new name), runs changed test files
themselves, maps gate files (`bin/3d`, `rig.yaml`, the hook) through `PATH_TESTS`, and always
adds the `SMOKE_TESTS` contracts (`test_imports.py`, `test_architecture_structure.py`); any
`conftest.py` change runs the whole suite. A one-module commit finishes in well
under two minutes. The **full suite** (about 4500 tests, roughly 10 minutes) runs in CI with
coverage on every PR, and `gh ship` refuses to merge until that CI run is green — so a test
the fast selection misses (a module that reaches it only through another `lib/` module, a
command exercised only by name through `bin/3d`, a `lib/data` file; see #153) still blocks the
merge. Run the full gate yourself with
`dev run test` (under the machine lock, or on a Runpod pod — see Machine resources) before
asking for review of a cross-cutting change. pytest's `tmp_path` dirs live in
`$XDG_CACHE_HOME/3d-cli/pytest` (default `~/.cache/3d-cli/pytest`), not `/tmp`, which is a RAM
tmpfs on the shared workstation (`tests/conftest.py`; `--basetemp` still overrides).

**Complexity gate (#707).** The pre-commit hook `30-lint-check` runs `rig lint check` on the WHOLE
content of every staged file (cognitive complexity <= 15, cyclomatic <= 20), not on your diff, and
`rig.yaml` has no baseline. The decision is to refactor: before you commit a change to a file, split
every function in it that `rig lint check --json <file>` reports (behavior-preserving extraction of
private helpers, guarded by the existing tests, one commit per file or area, `(Refs #707)`) —
never raise the limits, suppress findings, or park the change as an uncommitted patch. Many files
still carry findings (for example `lib/printops/watch_incidents.py`, `printer_tasks.py` and
`todo_cli.py`; `rig lint check --json lib/printops` lists them), so run
`rig lint check --staged --json` before each commit and expect to split the flagged functions of
any file you stage. The files #707 had to touch (the printops spool, location, drying, calibration
and gate modules, `printops_checks.py` and the FakeSpoolman test double) are already cleared.

**Tests that run git get a clean `GIT_*` environment — always.** A git hook exports
`GIT_DIR`, `GIT_INDEX_FILE` and friends for the repo being committed, and every subprocess
inherits them: on 2026-10-14 a test's `git init` in `tmp_path`, run by the pre-commit hook in
a linked worktree, set `core.bare=true` in the main checkout's shared `.git/config`, and its
`git add` replaced the commit's index. `tests/conftest.py` now strips the repo-locating
variables (`GIT_REPO_ENV`, the `git rev-parse --local-env-vars` list) at import and for every
test; never re-export them in a test, and give any subprocess env you build by hand the
same treatment. `tests/test_conftest.py` pins this with a throwaway checkout.

Unit tests live in `tests/` (registry/alias resolution, errors formatting, score IoU/AE
math, param parsing, env helpers). User-visible command behavior must also have e2e
coverage that calls `bin/3d`: every new command, flag, alias, shell-facing workflow, and
docs/help behavior needs at least one e2e test. Unit tests are still required for pure
logic. `tests/test_cli_smoke.py` runs `3d <cmd> --help` for EVERY registered command and
the safe commands on `examples/cube.scad` (skipping when a tool is absent). `tests/e2e/`
is part of the normal pytest sweep run by `dev run test`; do not maintain a separate matrix.
`tests/test_imports.py` enforces the stdlib-only rule. `dev run test` also runs ruff over
`lib/ + tests/` (rules in `pyproject.toml` `[tool.ruff.lint]`: the defaults plus `PERF`, `C4`,
`SIM`, `B`, `UP`; any ignore is a per-line `# noqa: CODE — reason`), shellcheck over every
git-tracked shell script (`*.sh` and sh/bash-shebang files; SKIPped with an install hint when
the binary is missing locally, always run in CI), and mypy over `bin/3d + lib/ + tests/` —
keep all of them clean.

## Agent worktrees

Agents MUST create new worktrees through the project CLI, not raw `git worktree add`:

```bash
3d worktree create roadmap/my-task --base main
cd ~/.config/superpowers/worktrees/3d-cli/roadmap-my-task
3d worktree doctor .
```

`3d worktree create` runs `uv sync --extra dev` in the new checkout and verifies that
`.venv/bin/ruff`, `.venv/bin/pytest`, and `.venv/bin/mypy` exist. This prevents the common
failure where a fresh worktree has only runtime deps, then pre-commit or `dev run test` fails
because `ruff`/`pytest`/`mypy` are missing. Use `--path DIR` only when the default
`~/.config/superpowers/worktrees/3d-cli/<branch>` location is unsuitable. Use raw git
worktree commands only when repairing `3d worktree` itself.

Roadmap and long-running tasks should be delegated to subagents whenever they can be split
into independent slices. Each subagent must work in its own worktree and must return the
branch/commit, changed files, tests, review status, merge blockers, and next action. If the
available subagent quota is full, do not drop the task or continue as if it were assigned:
record it in the active worktree/status note or roadmap queue with the intended branch
name, scope, dependencies, and launch order, then start it when capacity frees up.

**Never use `git stash` while other worktrees of this repo are active.** The stash is one
stack shared by every worktree: three agents stashing and popping around concurrent rebases
each popped another's entry, and three ports landed in the wrong branches (2026-10-13). To
park unfinished work, make a WIP commit on your own branch (amend or squash it later), or
save `git diff --binary HEAD > ~/.cache/3d-cli-recovery/<worktree>-<time>.patch` (not
`/tmp`, a tmpfs wiped on reboot) and apply it back in the same worktree. Dropped stash
entries survive as dangling commits (`git fsck --no-reflog | grep commit`); never run
`git stash clear` while recovering.

## Machine resources

`3d` runs on a shared workstation (16 cores) next to other agents, slicers and the owner's
desktop. `lib/cli/resources.py` is the ONE place that sizes parallelism:

- `max_workers()` — `THREED_MAX_WORKERS` when set (integer >= 1), else
  `min(6, cpu_count // 2)`. Every worker pool / semaphore (render `--multi`, fit-camera
  candidate renders, video frames) takes its size from `pool_size()`/`max_workers()`;
  never size a pool from `os.cpu_count()` directly. An explicit `--jobs N` still wins.
- `cap_threads()` — the dispatcher sets `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`,
  `MKL_NUM_THREADS`, `BLIS_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`, `NUMEXPR_NUM_THREADS`,
  `NUMBA_NUM_THREADS` to `max_workers()` before any subprocess (values already set win), so
  numpy/scipy/trimesh in every `lib/*.py` tool stop starting a thread per core.
- `tests/conftest.py` applies the same caps to the suite, and `pytest -n auto`
  (pytest-xdist, if installed) gets `max_workers()` workers instead of one per core.

Heavy runs on the shared machine (a full `dev run test`, big mesh/G-code checks) go one at a
time under the machine lock with a memory cap, `flock /tmp/3d-cli-heavy.lock systemd-run
--user --scope -q -p MemoryMax=6G
-p MemorySwapMax=0 -p CPUQuota=600% nice -n 10 <cmd>`. With the load average above ~12, run a
full suite on a Runpod pod instead (`runpod-run --cpu cpu3c-8 --apt openscad,imagemagick --
uv run pytest tests -q`, skill `runpod-offload`). A slow tool is a bug: profile it
(`py-spy record`, cProfile) and fix the algorithm before adding hardware.

## A ready project 3MF exists: patch it, do not re-slice

When the task is "print / reprint X on printer B" and a slicer project `.3mf` of X already
exists (made for printer A), that file IS the source of truth for orientation, supports,
walls and infill. Do not re-derive them from the STL. The fast path, in order:

1. `3d retarget X.3mf --to B --keep N [--process PRESET] [--preset easy-release-supports] [--set K=V] --dry-run` —
   one second, no slicer. It prints the footprint vs the bed and exits 1 if the part cannot fit
   at any Z rotation (then, and only then, change the orientation: the minimum tilt, not a new
   search from scratch).
2. Same command without `--dry-run` (+ `--gcode OUT` to slice it), then the usual G-code gates
   (`3d print-preflight`).

A single-part reprint on a known printer is a fast-path job: no multi-angle renders, no
worktree-per-experiment, no per-task slicing script; the G-code gates are the verification.
A 0.08 mm `layer_height` with tall tree supports makes a big G-code (1,465 layers, 62 MB; the Orca run
itself is ~26 s, so a long wall time means the job sat behind the shared heavy-run lock): pass `--process` for a
0.20 mm preset of the target printer unless the part needs finer layers. See
`docs/notes/2026-10-22-slow-spoon-k1se-analysis.md`.

## User proof/reporting requirements

The project owner wants progress reports in Telegram for this workstream. When reporting
`fit-camera`, spatial-awareness, image-to-3D, or proxy-alignment progress, send the report
through a trusted `tg` CLI path, not an arbitrary repo-local executable from `PATH`. Use
`$TG_CLI_PATH` only when it is an absolute, executable path that resolves outside the repo
or worktree and matches the trusted local installation (`~/.files/bin/tg` or its target
under `~/.files/repos/tg-cli/`). Otherwise use `~/.files/bin/tg` in the owner's local
environment. `command -v tg` may be used only to confirm that it resolves to the trusted
path. The recipient comes from the trusted `tg` CLI configuration (`~/.config/tg-cli/.env`,
`TG_CHAT_ID`); do not invent chat IDs in repo docs. Expected text-report shape is
`$TG_CLI --format html "<message>"`, with files/photos passed through the same trusted CLI.
Do not leave the only report in chat. If a trusted `tg` or its recipient config is
unavailable, say so explicitly in chat, include the unsent report text, and record that the
Telegram report is queued rather than silently treating it as delivered. Record queued
reports in the active worktree/status note; if no such note exists, create
`docs/notes/queued-telegram-reports.md` with timestamp, scope, intended recipient, and full
message body.

Every status report for this workstream, including single-worktree `fit-camera`,
spatial-awareness, image-to-3D, and proxy-alignment work, must immediately state: what is
being done now, current status, what is already done, what is unfinished or blocked, what
will happen next, which worktrees/branches are involved, and which verification/review
steps have passed. If work continues after the report, say that work continues and name
the next concrete step.

Do not call a diagnostic image a proof unless it includes the human-inspectable inputs and
outputs. This is the acceptance bar for claimed success reports, not a statement that the
current CLI already emits every artifact or every final schema field. For reference-matching
work, an accepted proof report MUST include:

- the original reference image, not only a mask or derived contour image;
- the model render in the same frame/camera;
- an overlay or error map that makes boundary mismatch visible;
- the reference mask or segmentation panel;
- the relevant JSON/metrics summary: boundary F1, symmetric contour Chamfer or SDF loss,
  p95 miss, coverage/bbox/crop/border diagnostics;
- a plain statement of whether this is success, warning, failure, or diagnostic-only.

When sending visual proof to Telegram, send the original reference and same-frame model
render before or alongside any diagnostic overlays. A Telegram proof report must name the
exact artifact paths and explain what the reviewer should see in the reference, render,
and overlay. Do not write vague claims such as "final PNGs look normal" without naming the
files and the visible evidence.

Instrumental-only panels such as masks, point clouds, proxy silhouettes, hulls, view-bank
heatmaps, or optimizer plots are useful diagnostics, but they are not success proof by
themselves. If the render and reference do not visibly align, say that the algorithm failed
or is still experimental. Do not describe such artifacts as "visually normal" or "proof".

Synthetic hidden-camera tests must not pass the hidden camera to the fitter. The hidden
camera is only for post-fit evaluation. Real-photo tests must be treated as failures until
the original reference, fitted render, and overlay all make sense to a reviewer.

Before `fit-camera`, spatial-awareness, image-to-3D proxy generation, or proxy alignment is
reported as complete, e2e tests must exercise the normal `bin/3d` user workflow and assert
the required proof artifacts, metrics, and explicit result label. If the command does not
yet emit a durable result label, the feature is not complete; report it as planned or
diagnostic work instead.

When reporting active worktrees, do not provide only a list. For each worktree include:
what changed, whether it is committed/pushed, whether it was reviewed, what verification
passed, why it is not merged yet, where the work is blocked or merely awaiting continued
work, and the next action needed. The report must make clear whether to continue, merge,
or delete the worktree.

## Engineering conventions

### Python
- **Typed.** Every Python module starts with `from __future__ import annotations` and has
  full type hints on functions (params + returns). Keep it **mypy-clean**:
  ```bash
  uv run --with mypy mypy lib/*.py
  ```
  Third-party libs without stubs (trimesh, manifold3d, open3d, cv2, scipy, pyvista) are
  handled by `mypy.ini` (`ignore_missing_imports` per module) — never a blanket
  `ignore_errors`, which would fake "clean". The full lint gate is `uv run ruff check
  lib/ tests/ && uv run mypy lib/ tests/` (also run by `dev run test`).
- **Async where it genuinely helps.** Independent OpenSCAD renders (multi-angle batches,
  fit-camera candidate evals, match-loop candidate evals) run concurrently via `asyncio`
  + `asyncio.create_subprocess_exec` / `gather`, bounded by a semaphore of
  `cli.resources.max_workers()` (see "Machine resources"; never `os.cpu_count()`).
  Keep a correct, ordered single-render path; do NOT async-ify trivially-sequential code.
- Run a bundled python tool through `cli.pyrun` (`exec_tool`/`run_tool("<deps>",
  "tool.py", args)`) — it resolves `.venv` → `uv` → system, the same tiers as the old
  `lib/pyrun` shim.

### No new bash
The CLI is Python everywhere. There are no `lib/cmd_*.sh` / `common.sh` / `pyrun` shims
anymore. Don't add bash; write a Python command module. (Cross-platform care still
applies: robust binary discovery on PATH + macOS app bundles, clear errors with the exact
install command, graceful degrade — never a silent false PASS. `cli/env.py` is the home
for tool discovery + the OS/install table.)

### Help text sync
> Generic rule: global skill `cli/help-docs-sync`. Project specifics:

Help text must be in sync between `lib/commands/<name>.py` (the `--help` USAGE string)
and `docs/commands/<name>.md` (the doc fragment). Every flag/option must have a concrete
example in both places. When a command's surface changes, both files must be updated in
the same commit.

### First-run bootstrap
> Generic rule: global skill `cli/idempotent-bootstrap` (idempotent, non-fatal if offline).
> Project specifics:

On any `3d` invocation (except commands that declare `bootstrap_openscad=False` on their
`Command`, e.g. `solid` and `qymcad`, which need no OpenSCAD libraries), if
`~/.config/3d-cli/.bootstrapped` is absent, the dispatcher
auto-installs the OpenSCAD libraries (BOSL2, NopSCADlib) into the repo `libs/` ONCE,
quietly (one-line notice), then touches the marker. It is **idempotent** and **non-fatal
if offline** (must never block `render`/`help`). `OPENSCADPATH` is auto-exported from
`libs/` by `cli/env.export_openscadpath()` (called in the dispatcher before any
subprocess) so `include <BOSL2/std.scad>` resolves with no manual step.

## Commit discipline (project specifics)

General commit hygiene — atomic commits, AI review before commit, the pre-commit
lint/type/test gate, and pushing regularly — is self-advertised by the agent-tools
skills (`atomic-commits`, `ai-review-before-commit`, `pre-commit-gate`,
`push-regularly`). Only the 3d-cli-specific overrides live here:

- **Direct-to-`main` workflow.** This project works directly on `main` — no
  feature-branch dance; that is where all history lives. After each commit or small
  batch, `git push origin main`. (This overrides the skills' default "push to a
  feature branch, open a PR".)
- **Review model roster + minimum bar.** The pre-commit `review` runner's baseline for
  this repo is `review -m codex -m gemini -m oc:fireworks/accounts/fireworks/routers/kimi-k2p6-turbo`
  (install/update from `https://github.com/alex-mextner/review-cli`). The minimum bar for
  THIS repo is Codex plus at least one independent non-Codex reviewer from a different
  provider/model family — a second Codex run does not count. If no independent non-Codex
  reviewer is available, record the provider-wide blocker; never silently treat
  single-review work as fully reviewed.
- **Co-Authored-By trailer** on commits:
  `Co-Authored-By: Claude Opus 4.8 (1M context) <noreply@anthropic.com>`

## Cancelling a print (MUST; owner order 2026-11-30, #789)

- Agents MUST NOT cancel a print — by `3d printer cancel`, the Moonraker/Creality API, a UI, a G-code
  or a macro (`CANCEL_PRINT`, `SDCARD_RESET_FILE`, an alias of one) — without the owner's FRESH, EXPLICIT consent in
  the conversation for that exact printer AND job. A previous permission to print, an earlier cancel, a
  monitor finding and `--yes` are not consent. When a print looks lost, PAUSE it (`3d printer -n NAME pause`),
  tell the owner with the evidence, and NEVER resume or cancel by yourself.
- Monitoring (`printer watch --job`, `guard`, `vision`, `watch`, subscriptions, the temporary agent) only pauses
  or alerts: `jobwatch.decide` never answers `cancel`, `--on-fail cancel` is refused, a legacy `on_fail: cancel`
  config is read as `pause`, a `Responder("cancel")` becomes a pause, every adapter's `cancel(consent)` refuses
  without an `OwnerCancel` (an intent token made in-process by the owner command, used once; not authentication) made
  for the job the printer runs right now (file and, where the printer keeps a history, its native job id), and `run_gcode` refuses cancelling lines,
  also with a line number or as a `MACRO=` callback (`printer_ops/cancel_guard.py`,
  `tests/test_printer_pause_only.py`). New monitor or agent code never constructs that consent
  and never calls `.cancel(`.
- The only cancel is the owner's `3d printer cancel NAME --yes --confirm-printer NAME --confirm-job FILE.gcode`.
  The typed names are an intent and typo check, NOT authentication and NOT the owner's approval: do not
  describe them as consent. A monitor bound to a job acts on it only while the printer's history shows that same
  job (file AND history id) running: a new native job with the same file name, or a history that cannot confirm
  the job, is not paused (the owner is told). Only when the history cannot be read at all does the pause (the
  safe side, resumable) still go out. The guard knows the two cancelling commands by name: a macro the printer
  config renames or wraps is not recognised, so never define one.
- A preflight or incident report that cites the bed, a baseline or a reference MUST show the actual reference
  image(s) with timestamp, Z, light state and the pass/fail verdict; check a suspicious baseline by hand
  (`3d printer bed check`, `bed reference --refresh`) before trusting a job to it.

## Command surface (post-refactor)

- `render` is the unified view/section command: `--view <name>`, `--multi [outdir]`,
  `--section [--plane …] [--at MM] [--part …] [--color] [--keep …]`, `--cam` manual override.
- `check` is the unified verification command (the acceptance master gate): with no
  selection flags it runs ALL applicable gates (manifold, consistency, printability,
  collision, silhouette); `--mesh/--printability/--collision/--manifold/--silhouette`
  select a subset; `--skip X` excludes. Prints a per-gate breakdown + overall PASS/FAIL.
- `multi`/`section` are thin command modules forwarding to `render --multi`/`--section`;
  `acceptance` is a declared **alias** of `check`. `mesh`/`printability`/`collision` are
  first-class commands (also reachable as the corresponding `check` selectors).
- `setup` and `libs install` are **removed** (the first-run bootstrap + `3d doctor`'s
  per-item install commands replace them); `libs path` / `libs list` stay (info). `doctor`
  stays (read-only). The repo test gate lives in `rig.yaml` and runs through `dev run test`.
- `openscad libs` installs OpenSCAD libraries into OpenSCAD's **user library folder**
  (`3d openscad libs <name> install|uninstall|update|where`, `list`, `path`) for models
  used outside `3d` (OpenSCAD app, bare `openscad`). Registry + manifest logic lives in
  `lib/registries/openscad_libs.py`; libraries shipped by this repo live in `openscad-libs/`
  (e.g. `WriteText`, the CC BY successor of Write.scad). Every mutation of a library runs
  under `library_lock(name)` (per-library flock), which also proves staging leftovers stale;
  a new mutating path must take it. See `docs/commands/openscad.md`.
- `web` starts the local dashboard (FastAPI + SSE + three.js SPA) — one **thin frontend**
  over the same `lib/` core (architecture §10). `commands/web.py` is the registry command
  (stdlib-only at top level; lazy-imports the optional web tier and raises a structured
  `MissingDependency` if fastapi/uvicorn are absent); the app lives in `lib/web/`. Config is
  `~/.config/3d-cli/web.json` — the same dir as the bootstrap marker. See `docs/commands/web.md`.
- `printer` drives real printers listed in `~/.config/3d-cli/printer-devices.yaml` through
  `lib/printer_ops/` adapters (`moonraker`, `creality-stock`); `printers` (plural) stays the
  MODEL registry. Every hardware write is an explicit subcommand: `upload` never starts,
  `start` needs `--yes` and `cancel` needs more (see "Cancelling a print"), `start` refuses busy printers and runs `print-preflight`
  (a FAIL blocks; `--force` alone does not override it: a forced start needs the owner's one-time Telegram
  hatch approval, `lib/printer_ops/force_hatch.py`; fix the cause of each FAIL instead). Tests use the loopback fakes in `tests/printer_fakes.py`;
  agents never point tests or ad-hoc runs at real printers. See `docs/commands/printer.md`.
- `printer supervise status|install|uninstall|quiet` is the ON-DEMAND AI supervision (`printer_ops/supervise.py`,
  `supervise_units.py`, `ondemand.py`, doctor check `printer-supervision`, #747): a systemd TIMER per printer
  (`3d-printer-ondemand@NAME.timer`, no process between checks) runs a ~20 ms one-shot check every 30 s
  (`python -S -m printer_ops.ondemand`, stdlib only, one request, state only in a RAM file under
  `$XDG_RUNTIME_DIR`, rewritten only on change, no journal line while idle) that starts the
  `3d-printer-watch@NAME` / `3d-printer-vision@NAME` workers only while a print runs and stops them after a grace
  period (the workers have no `[Install]`; a stopped worker is the right state for an idle printer; keep
  `ondemand.py` free of heavy imports: `tests/e2e/test_printer_ondemand_workflows.py` pins its cost). The user
  units are SHIPPED from the repo (no hand-made unit, no `--dry-run`, no gate on a marker; `watch --install-service`
  is gone); the workers carry `Restart=always` and an `ExecStopPost` one-line tg when one dies during a print, and
  a heartbeat that `status`/doctor judge; linger, waiting for a switched-off printer and catching a print start from
  any route are the timer's check.
  The owner's requirement (2026-10-24): AI control of printers must ALWAYS work while a print runs, also when the
  printer is powered off between prints, however a print was started, with Home Assistant and without it
  (`tests/test_printer_supervision_ha_free.py`, `tests/test_printer_supervision_e2e.py`). The `NAME.intentional-off`
  marker only silences unreachable alarms. Tests never touch `~/.local/state/3d-cli` (`conftest` redirects
  `XDG_STATE_HOME` per test). See `docs/commands/printer.md#always-on-supervision`.
- `printers` (plural) is the model registry AND the fleet-wide actions, as self-registering subs in
  `lib/printers_cli/<sub>.py` (`SUB = Sub(...)`, found by `printers_cli.discover()`; adding one edits no
  shared file): `spools|load|unload|swap|filament` (the filament in the printers, thin over printops and the
  adapters, `--dry-run`/`--json`), `doctor` (`lib/printer_doctor/`: a registry of drop-in checks in
  `checks/*.py`, each with a severity, evidence and an optional fix of risk class safe / needs-yes /
  manual-only; `--fix` applies only safe fixes, `--yes` the needs-yes ones, every applied fix is verified by
  re-running its check and journalled; a new check is one module) and `fw` (`lib/printer_fw/` + vendor
  profiles as YAML data in `lib/data/firmware/`: `status|plan|backup|apply`, `apply` is a dry run by default
  and with `--yes` needs a fresh backup, the typed printer name and an idle printer; the runbooks' pitfalls
  are machine-checked guards). All of it is fleet-driven: nothing is keyed on a printer name
  (`tests/test_printer_doctor_parity.py`, `tests/test_printer_fw_parity.py` scan for it), and tests use
  loopback fakes and an injected ssh runner, never a real device. See `docs/commands/printers.md`,
  `printers-doctor.md`, `printers-fw.md`, `docs/printers/firmware-profiles.md`.
- `retarget` moves a slicer project `.3mf` to another printer in seconds (target preset, one extruder, kept
  objects, fit to the bed, `--set`/`--preset`); `slicing/{retarget_3mf,orca_presets,bed_fit}.py`, `docs/commands/retarget.md`.
- `colour-regions` turns per-face surface labels into colour groups and conformal colour volumes (`build`,
  `shell-volume`), carries labels or one approved class onto a newer mesh (`transfer`, `transfer-class`, `classify`),
  snaps label borders onto creases (`snap`) and judges the result (`verify`: border on a geometric edge, volumes follow
  the labels, each with a teeth test that must be able to FAIL). The colour of a label name lives in the project's
  rules file, never in the code; `colour_regions/`, `docs/commands/colour-regions.md`. A colour border is a mesh edge
  between two label groups, not an outline drawn from a picture.
- `print-preflight` runs EVERY G-code gate (bounds, overhangs, slicer warnings, head
  sequence, mix face, mix layers, thumbnails, visible faces); a new G-code gate is added to
  `printer_ops/preflight.run_preflight`, never left as a separate step, and a gate without
  its input is a SKIP that names it. Slicer warnings are never filtered away: every one is
  recorded in `NAME.slice-warnings.json` (`3d slice-warnings record`, or `3d slice`) and
  resolved or accepted with a reason. The full model → slice → G-code → start order is
  `docs/workflows/print-pipeline.md`.
- A G-code never lacks its thumbnails (the Orca CLI writes none): every code path that runs a
  slicer calls `slicing.thumbnails.finalize_*` on its output before the G-code is hashed or moved,
  `3d printer upload|start` call `fix_in_place`, `print-preflight --fix` repairs. A new slicing
  entry point without it fails `tests/test_thumbnail_guard.py`; layers in
  `docs/commands/gcode-thumbnails.md`.

## Verification before "done"

Run the full list, not a subset:
- `3d render f --view left`, `--view 3-4`, `--multi`, `--section --plane YZ --color`
  produce correct PNGs on an **asymmetric** model (cube is square in XY — left/front look
  identical on a cube; verify direction on `-D depth=40` or an L-shaped fixture). A section
  PNG must visibly show the **cavity** — "a PNG exists" is not proof it cut.
- `3d check examples/cube.scad` runs all gates by default; `--mesh` alone runs only mesh.
- First-run bootstrap: `rm ~/.config/3d-cli/.bootstrapped` then any `3d` cmd re-bootstraps.
- `dev run test` green (ruff + pytest + mypy); aliases still work; the smoke harness covers every
  command's `--help`.
- Everything committed atomically, codex-reviewed, and PUSHED to origin.

## Default delivery to printer memory (owner order 2026-11-30)

For every approved, validated print, upload the ready G-code to the selected printer's local memory even when the owner will start it later from the panel. Verify the remote byte length and SHA-256 by reading the file back where supported; report the exact panel filename, materials, time and required filament. Keep thumbnails. An existing identical uploaded file needs verification, not another upload. Uploading does NOT authorize starting or resuming. Never overwrite a running job or upload while the printer is busy; explicitly report a pending upload instead of claiming it is queued. All editable models and print deliverables stay in `~/xp/garage-band/projects/<project>`; versions belong in Git.

## OWNER_U1_ADHESION_TRAVEL_20261203
- U1 T1 nozzle is 0.4 mm (owner-confirmed; firmware and ledger agree). Never reintroduce the obsolete 0.2 mm fleet record.
- All Штампарня jobs: add mouse ears where geometrically possible; use the slicer ear-radius field 6 mm (12 mm diameter). Brim-object gap 0, elephant-foot compensation 0. Check actual first-layer contact, not just UI values. Exceptions (tiny mating surfaces/TPU damage/clearance) require a recorded reason, not silently reverting.
- U1 after collisions: Normal Lift Z-hop 0.8 mm on all heads, all surfaces. Check BOTH printer and per-filament overrides and actual travel G-code before EVERY job. No Slope/Auto silently overriding it; any exception must be recorded. Disable reduce-infill-retraction, enable avoid-crossing-walls.
- Prime tower: 8 mm brim, 30 mm tower width, reinforcing ribs, black PLA tower shell; keep prime volume at vendor 45 mm3 unless physically calibrated. Enlarged brim must fit plate and not overlap objects.
- Do not remove safety-relevant material or prime volume solely to meet a mass target. The failed Ira walls used 0.42 mm skins; use continuous multi-line walls, cross-reinforcement and a strong upper rim, check section coverage in G-code.
- Camera references ONLY when idle/not paused, plate empty and installed, light ON and read back, head parked away and >=85% plate visible, correct Z and plate recorded. Old unvalidated/dark/mismatched references must not be promoted to valid by assertion.
- No automatic cancellation or resume. Failed Ira job must not be resumed after owner cleared bed. Only PAUSE/ALERT; cancellation requires fresh named-job owner permission.
- New render files to Telegram as individual images/albums, NOT render archives. Phone previews USDZ. No commits requested.

Before every U1 upload/start, run python3 ~/.local/share/3d-cli/policies/u1-print-check.py FILE.gcode in addition to native preflight. Must pass or have a documented owner-approved exception. This offline checker never cancels/resumes a print.


## NO_CHATGPT_IMAGEGEN — прямое требование пользователя
- НЕ использовать ChatGPT image_gen / DALL-E для этого проекта, даже для «Blender-style» картинок. Не подменять CAD рендерами выдуманной конструкции.
- Рендеры, размерные виды, видео и USDZ получать из действительной последней CAD/Blender-модели. Сверять геометрию по хешам источников.
- Текущая задача меняет только визуальный материал: бордово-малиновый снаружи, чёрный внутри, бежевые ручки. Печатную геометрию, размеры и настройки принтера не менять.
- В Telegram отправлять отдельные изображения или альбом, видео и USDZ; НЕ архивы рендеров.
- Draw-cli разрешён только для итогового интерьерного монтажа из настоящего рендера и исходной фотографии Иры; запрещены backend chatgpt/codex/chatgpt-browser. При отсутствии пригодного backend — честный композит настоящего рендера, не выдуманная модель.
- Демонстрационные предметы имеют документированные размеры и реальные референсы. Неподтверждённые габариты помечать, не уменьшать предметы незаметно ради посадки.


## CLOSE_UP_VISIBLE_PRINTS — owner rule 2026-12-04
For functional printed parts viewed closely, prioritize stable extrusion and clean external surfaces, not merely maximum speed. Use the real latest reinforced CAD; do not revert to thin-wall trials.
- Prefer Inner/Outer/Inner (`inner-outer-inner wall`) where at least 3 actual paths fit. This is NOT Outer/Inner/Outer. Thin two-path color skins do not acquire a third path merely from the setting. For unsupported overhangs and TPU use Inner/Outer if necessary; inspect paths.
- Start U1 PLA visible outer walls at 60 mm/s, 1000 mm/s²; top skin 30 mm/s, inner 120 mm/s, 2500 mm/s². These are conservative engineering defaults, not calibrated universal optima. Retain each filament's volumetric cap.
- Monotonic-line tops, coherent hidden/corner seams, no random seams on display faces; stagger internal seams where suitable. No infill-first by default. Do not turn on Precise Wall as a ritual: it is not a replacement for fit calibration and adds nothing to sandwich ordering in versions where ignored.
- Variable layer envelope for 0.4 nozzle: 0.08–0.32 mm, first layer 0.20. Use thick layers on simple vertical sections, thin layers on slopes/rounded lips and precision features. Do not use 0.08 everywhere or silently claim a profile is variable: read actual ;HEIGHT and Z paths. Use identical profiles for prime-tower objects; some Snapmaker versions reject different-height objects even with a shared intended profile. Do not remove tower or safety checks to work around that.
- Ironing only on suitable visible horizontal PLA surfaces after a tuning coupon, not by default on narrow rims, TPU, bridges or functional fits. Scarf seams require tuning; sharp corners can hide standard seams more reliably.
- U1 hard owner adhesion/travel defaults: continuous brim6mm gap0 on thin/open frames; ears6mm gap0 permitted only on broad solid rectangular footprints; elephant-foot compensation0; prime tower width30mm/rib, brim8mm, prime45mm³ following prior tower failure; full vertical Normal Lift0.8mm including filament overrides, avoid crossing walls. Check effective final G-code on every print; do not sacrifice bonding for cosmetic settings.
- User approves print now; no commits requested. Upload files into printer storage with readback before start. Fresh idle/empty bed; fresh lit parked-head references when possible. Only PAUSE on monitor failure, never cancel or automatically resume.
Sources accessed 2026-12-04:
https://github.com/OrcaSlicer/OrcaSlicer/wiki/quality_settings_wall_and_surfaces
https://github.com/OrcaSlicer/OrcaSlicer/wiki/quality_settings_layer_height
https://github.com/OrcaSlicer/OrcaSlicer/wiki/prepare_variable_layer_height
https://github.com/OrcaSlicer/OrcaSlicer/wiki/quality_settings_seam
https://github.com/OrcaSlicer/OrcaSlicer/wiki/quality_settings_ironing


## ADHESION_BY_CONTACT — owner rule 2026-12-06 (supersedes universal mouse ears)
- Thin walls, open frames, small/line-contact bases: CONTINUOUS brim 6 mm, brim-object gap 0. Use outer_and_inner for open frames so internal long edges also attach; not a detached skirt.
- Broad solid rectangular first-layer footprints may instead use mouse ears 6 mm, gap 0. This exception is based on actual first-layer contact, not the bounding box.
- Never use mouse ears alone on tall thin/open frames simply to save filament. Inspect first-layer toolpaths for continuous contact, sufficient space and connected brim along long edges.
- Elephant-foot compensation remains 0. Prime tower retains the stronger existing 8 mm brim, 30 mm width, ribs and 45 mm3 prime; do not shrink it to 6 mm.
- Preserve full vertical Normal Lift Z-hop 0.8 mm in machine AND filament settings, avoid crossing walls, visible-face quality settings and the reinforced CAD.
- Verify effective per-object brim options in the actual 3MF and actual first-layer paths; global footer alone is not enough for mixed brim/ear jobs.
- Current owner request: upload corrected jobs into U1 memory ONLY. Owner is clearing the plate; do not start, resume, cancel, home or move the printer. The old failed job is paused, not a successful print.
