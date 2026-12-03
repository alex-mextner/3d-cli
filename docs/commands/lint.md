# `3d lint` — advisory repository and model lint rules

The default modes run lightweight advisory lint rules. Use `dev run test` for the
repository gate and `3d check` for SCAD geometry/printability acceptance. The
`--assembly` mode runs the normal blocking assembly gate, including functional covers.

## Usage

```
3d lint [--all | paths...] [options]
3d lint --assembly SPEC [--json]
3d lint --printops [--live] [--fleet FILE] [--weigh-days N] [--api URL] [--token TOKEN] [--json]
```

| Option | What |
|---|---|
| `--all` | Scan repository `lib/*.py` and `lib/**/*.py`. |
| `--json` | Print machine-readable output. For `.scad` model lint this is equivalent to `--format json`. |
| `--rule RULE` | Run one rule. Repository rule: `no-subject-leakage`; model rules are shown by `--list-rules`. |
| `--format text|json` | Model lint report format. |
| `--strict` | Fail when model warnings are present. |
| `--off ID` | Disable a model rule for this run. |
| `--warn ID` | Set a model rule to warning level for this run. |
| `--error ID` | Set a model rule to error level for this run. |
| `--list-rules` | Print registered model rules. |
| `--assembly SPEC` | Run the normal `assembly check` on a spec/project, including functional cover contracts. Only `--json` may be combined with this mode. |
| `--printops` | Lint the PrintOps data instead of code (below). |
| `--live` | With `--printops`: also compare each reachable printer's heads and nozzles with the fleet (read-only). |
| `--fleet FILE` | With `--printops`: lint FILE instead of `<repo>/fleet/printers.yaml`. |
| `--weigh-days N` | With `--printops`: `spools/not-weighed` fires after N days without a weighing (default 30). |
| `--api URL`, `--token TOKEN` | With `--printops`: the 3d-api (scope `read`) that runs the data rules; default `$PRINTOPS_API` / `$PRINTOPS_TOKEN` / `~/.config/3d-cli/printops.yaml`. |

```bash
3d lint --all
3d lint lib/preprocess_reference.py
3d lint --all --rule no-subject-leakage --json
3d lint examples/cube.scad --format json
3d lint bracket.scad --strict --error naming/id-kebab
3d lint bracket.scad --format json | jq '.files[].findings[].rule_id'
```

Model lint reads OpenSCAD metadata comments such as `// @part body-shell`,
`// @anchor clip-left`, and `// @view front-left`. It warns about unknown tags,
missing tag values, duplicate object-model ids, and non-kebab-case identifiers before
the model reaches heavier render/check loops.

Exit codes: 0 for no failing findings, 1 for repository findings or model findings that
fail the selected levels, 2 for invalid invocation.

## Functional assembly lint

`3d lint --assembly assembly.yaml --json` runs the same geometric gate as
`3d assembly check assembly.yaml --json`. It checks the actual posed meshes, not
source comments or a saved verdict. Every `covers` contract checks all four walls
from the required mouth to the roof, openings occupied by real components, actual
rib interference and continuous backing near the roof. Physical fit and retention
remain **UNVERIFIED** even when the geometry passes.

See [Functional cover contracts](assembly.md#functional-cover-contracts) for the
schema and supported geometry. Contracts embedded by `assembly position` are
automatically rechecked by normal print preflight when the source 3MF is present.
(`--printops`: 1 only for errors; warnings are printed but pass.)

## PrintOps data (`--printops`)

Rules for [`fleet/printers.yaml`](../../fleet/printers.yaml) (see [`3d printer`](printer.md#fleet-registry)),
run in CI by `tests/e2e/test_printops_fleet_workflows.py` on the repo file and on broken fixtures:

| Rule | Checks |
|---|---|
| `fleet/schema` | the file parses; every key is known; owner/access/head/nozzle/AMS/plate values are in their sets; heads are T1..Tn at index 0..n-1; an unusable head has a reason; offline printers carry no device settings, full/read-only ones have `adapter` and `host` |
| `fleet/device` | the device settings are valid `printer-devices.yaml` settings |
| `fleet/model-known` | `model` is in [`3d printers list`](printers.md) |
| `fleet/live-topology` | `--live` only: head count = the printer's extruders, each head's `extruder` exists, nozzle diameters match the printer config. Read-only: one Moonraker `GET /printer/objects/query?configfile=settings` or one Creality status read per printer; offline printers are never probed; an unreachable printer is a warning |
| `maintenance/rules-schema` | [`fleet/maintenance-rules.yaml`](../../fleet/maintenance-rules.yaml) (see [printops-maint.md](printops-maint.md#maintenance-rules-and-due)) parses; rule ids unique, printers in the fleet file, components/tasks/scopes/thresholds known with limits > 0, a `source` per rule; `invalidates:` maps each component × kind once to a known calibration trigger. No file = no rules; `THREED_MAINTENANCE_RULES=<path>` lints another one |

Rules over the live data (Spoolman + the PrintOps DB) run inside 3d-api (`GET /v1/lint`,
read-only) whenever a 3d-api is configured; without one they are skipped and the report says
so (`data rules: skipped …`). An unreachable or refusing 3d-api is a `printops/api` error.
Each PrintOps slice adds its rules as `lib/printops/lint_<slice>.py`
([`printops.datalint`](../../lib/printops/datalint.py)):

| Rule | Level | Checks |
|---|---|---|
| `spools/remaining-negative` | error | the spool ledger books more than the spool had (estimates over-count, or the spool was swapped): weigh it |
| `spools/no-tare` | warn | no empty-spool weight anywhere in the tare chain ([printops-spool.md](printops-spool.md#tares-empty-spool-weights)), so it cannot be weighed |
| `spools/not-weighed` | warn | never weighed, or last weighed more than `--weigh-days` days ago; a sealed, unused spool received with a known net is exempt |
| `maintenance/open-fault` | warn | a fault is open on a printer or head (the head counts as unusable until it is closed) |
| `maintenance/fleet-drift` | warn | `fleet/printers.yaml` disagrees with the recorded state: an open fault on a `usable: true` head, a closed seeded fault on a `usable: false` head, or a nozzle other than the last recorded swap |

```bash
3d lint --printops
3d lint --printops --live --json | jq '.findings[] | select(.level == "error")'
3d lint --printops --fleet tests/broken-fleet.yaml
PRINTOPS_API=http://192.168.0.39:8765 PRINTOPS_TOKEN=po_… 3d lint --printops --weigh-days 14
```
