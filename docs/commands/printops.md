# `3d printops` — PrintOps through 3d-api

PrintOps keeps track of filament spools, printer slots, drying and print gates for the printer
fleet. The data lives on the Odroid: spool identity and remaining weight in
[Spoolman](https://github.com/Donkie/Spoolman) v0.27.0, everything else in the PrintOps SQLite
DB owned by the **3d-api** service. `3d printops` is a thin client: it talks HTTP to 3d-api
(the only writer to Spoolman). Service layout, ports, volumes and backups:
[services/3d-api/README.md](../../services/3d-api/README.md). Epic:
[#154](https://github.com/alex-mextner/3d-cli/issues/154); this command: [#158](https://github.com/alex-mextner/3d-cli/issues/158).

## Configuration

`health` and `events` need the API URL; `events` also needs a token with the `read` scope.
First match wins:

1. `--api URL` / `--token TOKEN`
2. `PRINTOPS_API` / `PRINTOPS_TOKEN` environment variables
3. `~/.config/3d-cli/printops.yaml`:

```yaml
api: http://192.168.0.39:8765
token: po_...
```

From outside the LAN use the Odroid's Tailscale address (`http://100.116.57.66:8765`); the
service is never exposed to the internet.

## Usage

```
3d printops health [--json] [--api URL] [--token TOKEN]
3d printops events [--since ID | --last N] [--follow] [--json] [--api URL] [--token TOKEN]
3d printops token create NAME --scopes SCOPES [--file PATH | --ssh HOST]
3d printops token list [--file PATH | --ssh HOST]
3d printops token revoke NAME [--file PATH | --ssh HOST]
3d printops deploy [--dry-run] [--host USER@HOST] [--dir DIR] [--backup-dir DIR] [--api URL]
3d printops backup [--dest DIR] [--spoolman-db PATH]
3d printops loc tree|add|show|set|mv|archive|unarchive|label|resolve|sync-fleet|resync …
3d printops spool ls|show|receive|move|load|unload|use|measure|empty|import-owned …
3d printops tare ls|add|show …
3d printops fields migrate-native [--apply] [--json] [--api URL] [--token TOKEN]
3d printops fields fill-defaults [--apply] [--json] [--api URL] [--token TOKEN]
3d printops dry start DRYER SPOOL_ID... [--temp C] [--hours H] [--rh PCT] [--weights ID=G,...] [--note TEXT]
3d printops dry finish SESSION_ID [--rh PCT] [--weights ID=G,...]
3d printops dry ls [--open] [--spool ID] [--limit N]
3d printops dry due [--all] [--check]
3d printops slots [PRINTER] [--json] [--api URL] [--token TOKEN]
3d printops anomalies [--status open,ack|resolved|all] [--printer NAME] [--limit N] [--json]
3d printops anomalies ack|resolve ID [--note TEXT]
3d printops gates snapshot [--out FILE] [--api URL] [--token TOKEN]
3d printops gates state PRINTER [--json] [--api URL] [--token TOKEN]
3d printops incidents report|ls|show|edit|confirm|resolve|dismiss|stats|context|from-watch|exposure …
3d printops maint components|nozzle swap|log|history|due|fault ls|open|close|sync-fleet …
```

| Subcommand | What |
|---|---|
| `health` | 3d-api status: DB migrations, Spoolman reachability and version, PrintOps extra fields registered, and the spool sync (how many spools differ between Spoolman and PrintOps, when the scheduled pass last ran, anomalies it could not fix). No token needed. Exit 0 = ok and nothing drifts, 1 = degraded/unreachable/drift. |
| `events` | The PrintOps event log (`slot.mismatch`, `spool.measured`, `drying.due`, …), oldest first; `--follow` streams new ones (SSE). |
| `token` | Mint, list and revoke 3d-api bearer tokens. Only sha256 is stored; `create` prints the token once. |
| `deploy` | Ship Spoolman + 3d-api to the Odroid as the compose project `printops`, install the backup timer, wait until healthy. |
| `backup` | Consistent snapshots of the PrintOps DB, tokens file and Spoolman DB (runs daily on the Odroid). |
| `loc` | The location tree: warehouse cells, dry boxes, dryers and the printer slots from `fleet/printers.yaml`; moves re-sync Spoolman's `location`; printable QR label sheets. |
| `spool` | Spool lifecycle — receive → store/move → load into a printer slot → unload → empty — with remaining as an interval (ledger), weighing and the idempotent `gen/plates.json` import. See [printops-spool.md](printops-spool.md). |
| `tare` | The sourced empty-spool weight DB (SpoolmanDB seed + own weighings) and the tare chain of a spool. See [printops-spool.md](printops-spool.md#3d-printops-tare). |
| `fields` | One-off, idempotent migration of the legacy PrintOps Spoolman extra fields (`spool_tare_g`, `printops_slot`, `printops_location_id`, `opened_at`, `tag_uids`) to Spoolman's native fields; dry run by default; `fill-defaults` gives filaments a default max print speed. See [`fields`](#fields) and [native-fields.md](../printops/native-fields.md). |
| `dry` | Drying sessions (start / finish / ls) and the spools due for drying by the `drying:` policy in `fleet/policy.yaml`. |
| `slots` | Every fleet printer slot by slot: what the printer reports loaded (live, read by 3d-api's poller), the spool bound to it in Spoolman, open anomalies. |
| `anomalies` | Slot reconciliation anomalies (type/colour/tag mismatch, empty slot with a spool, unknown filament, impossible bindings, a printer head `spool load` could not write); `ack` / `resolve` them. |
| `gates` | The PrintOps state the material gates of [`3d print-preflight`](print-preflight.md#printops-material-gates) read (spool per slot, filament data, remaining interval, drying), and its offline snapshot for the slicer hook. |
| `incidents` | Print incidents with an auto-filled snapshot (job, layer, G-code temperatures/speed/flow, spool, lot, drying), drafts from `3d printer watch`, rates per kg and per print-hour by vendor/filament/lot/printer/head. See [printops-incidents.md](printops-incidents.md). |
| `maint` | Printer components (nozzle per head, PTFE, hotend, plates, …) seeded from `fleet/printers.yaml`, nozzle swaps and component work that invalidate calibrations, the maintenance log, faults (the U1's broken T2), and the due rules of `fleet/maintenance-rules.yaml` from Moonraker job history. See [printops-maint.md](printops-maint.md). |

Subcommands are self-registering modules in `lib/printops/cli/<sub>.py`; later PrintOps slices
add theirs there.

### `health`

- `--json` — print the raw `/v1/health` body plus `spool_sync` (the `/v1/spool-sync/status` answer).
  `3d printops health --json | jq '.spoolman.extra_fields.missing'`
  `3d printops health --json | jq '.spool_sync.last_pass.drift'`
- `--api URL` — 3d-api base URL.
  `PRINTOPS_API=http://192.168.0.39:8765 3d printops health`
- `--token TOKEN` — bearer token (health itself does not need one).

```
3d-api http://192.168.0.39:8765  ok  (version 3f9c2a1b7d10)
  db        ok  migrations 1  last event #0
  spoolman  ok  v0.27.0  extra fields ok
  spool sync  ok  0 drift, last pass 2026-11-01T21:40:11.312Z, every 60 s
```

A drifting spool prints `spool sync  DRIFT  3 drift, … → 3d printops spool drift` and the command exits 1
([spool-sync.md](../printops/spool-sync.md)).


### `events`

- `--last N` — the newest N events (default 20 when `--since` is not given).
  `3d printops events --last 100 --json | jq -r 'select(.kind == "slot.mismatch") | .subject'`
- `--since ID` — events after event `#ID`; the plain output ends with the cursor to pass next time.
  `3d printops events --since 42`
- `--follow` — keep streaming (Server-Sent Events) until Ctrl-C; with `--since`, replay from there first.
  `3d printops events --follow`
- `--json` — one JSON object per line: `{id, at, kind, subject, payload, actor}`.
  `3d printops events --follow --since 42 --json > events.jsonl`

### `token`

Tokens carry independent scopes: `read`, `write`, `printer-control`, `camera` (`camera` is only
accepted by `PUT /v1/camera-nodes/{name}` with `{name}` = the token name: the token a camera node keeps on its SD card). The tokens file on the
Odroid is `/home/ultra/printops/data/api/tokens.json` (`/data/tokens.json` in the
`printops-api` container); the API re-reads it on change, so no restart is needed.

- `--scopes LIST` — scopes for `create`.
  `3d printops token create ha --scopes read --ssh ultra@192.168.0.39`
- `--ssh HOST` — run the command inside the `printops-api` container on HOST over ssh; the new
  token is printed locally and stored nowhere but as sha256 on the Odroid.
  `3d printops token create bot --scopes read,write --ssh ultra@192.168.0.39`
  `3d printops token create topcam --scopes camera --ssh ultra@192.168.0.39`
  `3d printops token list --ssh ultra@192.168.0.39`
  `3d printops token revoke bot --ssh ultra@192.168.0.39`
- `--file PATH` — operate on a local tokens file instead (tests, a local 3d-api).
  `3d printops token create cli --scopes read --file ./tokens.json`

### `deploy`

Steps, each printed before it runs: create `DIR/data/{api,spoolman}` and the backup dir →
rsync `bin/3d lib fleet pyproject.toml services/3d-api` to `DIR/src` →
`docker compose -p printops -f services/3d-api/compose.yaml up -d --build` → enable
`printops-backup.timer` (systemd `--user`) → poll `/v1/health` until `ok` (up to 5 minutes).
It never touches the Home Assistant compose project and never restarts HA.

- `--dry-run` — run rsync with `--dry-run --itemize-changes` (shows what would change) and only print the rest.
  `3d printops deploy --dry-run`
- `--host USER@HOST` — ssh target (default `ultra@192.168.0.39`).
  `3d printops deploy --host ultra@odroidn2 --api http://100.116.57.66:8765`
- `--dir DIR` — remote base dir (default `/home/ultra/printops`).
  `3d printops deploy --dir /home/ultra/printops`
- `--backup-dir DIR` — snapshot dir inside HA's backed-up config dir (default `/home/ultra/homeassistant/printops-backup`).
  `3d printops deploy --backup-dir /home/ultra/homeassistant/printops-backup`
- `--api URL` — health URL to wait on (default `http://<host>:8765`).

### `backup`

Writes `DIR/printops.db`, `DIR/tokens.json` (if present) and `DIR/spoolman.db` (if
`--spoolman-db`/`$SPOOLMAN_DB` is set), each via the SQLite online-backup API, checked with
`PRAGMA integrity_check`, then atomically renamed. Exit 1 if any item failed. On the Odroid
`printops-backup.timer` runs it daily at 04:15 into `/home/ultra/homeassistant/printops-backup/`,
which Home Assistant's automatic daily backup (it ran 04:50–05:11 on the last three days; 3 copies kept) then includes.

- `--dest DIR` — backup directory (default `$PRINTOPS_BACKUP_DIR`).
  `3d printops backup --dest ~/printops-backup`
- `--spoolman-db PATH` — Spoolman's `spoolman.db` (default `$SPOOLMAN_DB`).
  `3d printops backup --dest /backup --spoolman-db /spoolman-data/spoolman.db`

Run it by hand on the Odroid: `ssh ultra@192.168.0.39 docker exec printops-api 3d printops backup`.

### `loc`

Where spools live ([#159](https://github.com/alex-mextner/3d-cli/issues/159), plan §5.2/§10.2).
A location is a **path** `SCHEME:NAME[/NAME…]` of at most 64 characters — Spoolman's
`location` limit — e.g. `WH:default`, `WH:A/S2/B3/04`, `drybox:1`, `dryer:1`. A scheme is a
letter then letters/digits/`_`/`-` (≤ 16); a segment is letters/digits/`.`/`_`/`-` (≤ 32);
`cell` as a scheme and `contents` as a segment are reserved. The parent of a path is the path
minus its last segment and must exist (and be active) first. Paths are unique ignoring case.
REF in the commands below is a path or the numeric id.

Kinds: `warehouse zone shelf box slot dryer dry_box`; `printer ams printer_slot` belong to
the fleet. **Printer slots** are not added by hand: `slot:<printer>` (kind `printer`),
`slot:<printer>/<head>` (e.g. `slot:u1/T3`, capacity 1; an unusable head keeps the fleet's
reason in its note) and, for AMS-like units, `slot:<printer>/<unit>/<n>` follow
`fleet/printers.yaml`: 3d-api re-syncs them on the first write request after the file changed
(a deploy) and on `loc sync-fleet` (reads never sync: run `loc sync-fleet` after a deploy); slots that left the fleet are archived once empty.

**Spoolman link.** A spool stored in a location has Spoolman `location` = the path — that text is
the only record of where it is (a move made in the Spoolman UI is a move). `show` lists the
spools whose `location` string is the path or a former path of the location. `mv` renames the whole subtree in one DB transaction,
remembers every old path as a former path of its location, then runs `resync`; if Spoolman is
down then, the move stays, the failure is printed (exit 1), spools still naming an old path
keep counting as inside the moved location, and `loc resync` repairs them later. `resync`
writes path + id onto every spool that belongs to a location (drifted strings, hand-typed or
former paths), then forgets former paths no spool names any more; until then no other location
can take such a path (409, "run `3d printops loc resync` first"). `archive` refuses a
location that still holds spools or active children (or when Spoolman cannot be asked);
archived rows keep their id (it is on printed tags) and `unarchive` revives them.

**Labels.** `label` renders a printable sheet locally (PDF or SVG, stdlib only): per location a
QR code and the path, kind and `loc-<id>`. The QR text follows decision D8: `cell:<path>`, or
the path itself for `dryer:` and `slot:` locations. Printing records the payload on the
location (`qr`); after a later move `tree`/`show` flag the label as `STALE`, and `resolve`
maps a scanned label to the location that printed it, even if another location has since taken
the old path (a typed path means its current holder). Default sheet: A4, 3 × 8 labels of 70 × 37 mm.

**NTAG213 on a cell** (written by `3d printops tag`, #175; `label --ntag` prints the bytes):
the NDEF TLV `03 <len> <message> FE`, ≤ 144 bytes for any 64-char path —
record 1 URI `https://www.home-assistant.io/tag/loc-<id>` (HA Companion fires `tag_scanned`
with tag id `loc-<id>`, stable across moves), record 2 Text (`en`, UTF-8) = the QR text. The
tag's UID is stored with `loc set REF --tag-uid UID`. `resolve` accepts any of: path, id,
`cell:<path>`, `dryer:1`, `slot:u1/T3`, `loc-<id>`, a tag UID, or an older printed payload.

- `tree [ROOT]` — the tree (or the subtree under ROOT); `--archived` includes archived ones, `--json` nests.
  `3d printops loc tree` · `3d printops loc tree slot:u1 --json | jq '.[0].children[].path'`
- `add PATH --kind KIND` — with `--capacity N` (spools it holds), `--humidity-sensor ENTITY`
  (HA RH sensor of a dry box; locations below inherit it), `--tag-uid UID`, `--note TEXT`.
  `3d printops loc add WH:default --kind warehouse` ·
  `3d printops loc add drybox:1 --kind dry_box --capacity 4 --humidity-sensor sensor.drybox_1_humidity`
- `show REF` — ancestors, children, label state, RH sensor and the spools inside (`--recursive`: whole subtree; `--json`).
  `3d printops loc show slot:u1/T3`
- `set REF` — change `--kind`, `--capacity`, `--humidity-sensor`, `--tag-uid`, `--note` (`""` clears).
  `3d printops loc set WH:A/S2 --tag-uid 04:A2:2B:1A:7F:61:80`
- `mv REF NEW_PATH` — rename / re-parent with the subtree; prints every renamed path and the Spoolman re-sync.
  `3d printops loc mv WH:A/S2 WH:B/S1`
- `archive REF` / `unarchive REF`.
  `3d printops loc archive WH:A/S2`
- `label REF...` — `--subtree` (every active location below each REF), `-o FILE` (default
  `location-labels.pdf`; SVG pages are `FILE`, `FILE-2.svg`, …), `--format pdf|svg` (default from
  `-o`), `--grid COLSxROWS` (default `3x8`), `--page a4|letter`, `--margin MM`, `--start N` (skip the
  first N cells of a partly used sheet), `--no-border` (no grey cut guides), `--ntag` (print each
  NTAG213 image as hex).
  `3d printops loc label WH:A --subtree -o shelf-a.pdf` ·
  `3d printops loc label dryer:1 slot:u1/T1 --format svg -o labels.svg --start 5`
- `resolve TEXT` — which location a scanned text names.
  `3d printops loc resolve cell:WH:A/S2`
- `sync-fleet` — re-materialise printer slots now. `resync` — rewrite drifted Spoolman `location`s.

REST (scope `read` for GET, `write` otherwise; paths go into the URL as they are):
`GET /v1/locations` (`{"tree": […], "count": N}`; `?flat=true`, `?archived=true`),
`GET /v1/locations/resolve?q=TEXT`, `POST /v1/locations` `{path, kind, capacity?, humidity_sensor_entity?, tag_uid?, note?}`,
`GET /v1/locations/{ref}` (with `ancestors`, `children`, `humidity_sensor`),
`GET /v1/locations/{ref}/contents` (`?recursive=true`), `PATCH /v1/locations/{ref}` (`{path}` moves;
`kind`, `capacity`, `humidity_sensor_entity`, `tag_uid`, `qr`, `note`, `archived: false`),
`DELETE /v1/locations/{ref}` (archive; 409 while not empty), `POST /v1/locations/sync-fleet`,
`POST /v1/locations/resync`. Events: `location.created|updated|moved|archived` (subject `location:<id>`).
### `dry`

Drying sessions record which spools went into which dryer location (kind `dryer` or `dry_box`,
e.g. `dryer:1`), at what temperature and for how long ([#162](https://github.com/alex-mextner/3d-cli/issues/162)).
`ls`/`due` need the `read` scope, the rest `write`; every subcommand takes `--json`, `--api`, `--token`.

- `start DRYER SPOOL_ID...` — open a session. Without `--temp`/`--hours` the spools' recipes decide:
  the **lowest** recommended temperature (nothing softens) and the **longest** time; a spool rated
  more than 5 °C away from the session temperature gets a warning. Emits `drying.started`.
  `3d printops dry start dryer:1 12 13`
- `finish SESSION_ID` — close it: every spool gets Spoolman `last_dried_at` = now and
  `dry_state` = `fresh`; emits `drying.finished` (`trigger: finish`). When target time elapses on a
  still-open session, 3d-api emits `drying.finished` (`trigger: timer`) once, as the "take them
  out" reminder.
  `3d printops dry finish 4`
- `--temp C`, `--hours H` — session temperature (20..150 °C) and target time (≤ 96 h).
  `3d printops dry start dryer:1 21 --temp 80 --hours 12`
- `--weights ID=G,...` — gross scale weights per spool, before (`start`) or after (`finish`). The
  difference is written as a ledger **note** (water lost — not filament usage: no Spoolman `/use`,
  no remaining-weight anchor).
  `3d printops dry finish 4 --weights 21=1171.5`
- `--rh PCT` — dryer humidity before/after. Default: read from the dryer location's Home Assistant
  humidity sensor when one is set (`3d printops loc` `--humidity-sensor`) and 3d-api has
  `PRINTOPS_HA_URL` configured (read-only `GET /api/states/<entity>`).
  `3d printops dry start dryer:1 12 --rh 48`
- `--note TEXT` — free text kept with the session.
- `ls [--open] [--spool ID] [--limit N]` — sessions, newest first.
  `3d printops dry ls --open`
- `due [--all] [--check]` — spools due (or wet) for drying, with the reason. Read-only; `--all`
  shows every active spool, `--check` first runs the periodic check now.
  `3d printops dry due --all --json | jq '.spools[] | {spool_id, state, reasons}'`

```
due     spool 14 (Elegoo PETG PETG Rapid black)  [medium]  @ WH:A/S2/B3  opened 41.2 d ago ≥ 30 d (medium)
wet     spool 3 (Polymaker PA6-CF PA6-CF)  [extreme]  dried 7.5 d ago ≥ 2 × 3 d (extreme)
```

**How "due" is decided.** `fleet/policy.yaml` → `drying:` gives every hygroscopic class
(`low|medium|high|extreme`) three limits: `max_days_opened` (days since Spoolman's native `first_used` for a
spool we never dried), `max_days_since_dried` (days since `last_dried_at`) and `max_rh` (% RH of the
spool's storage location — its own or nearest ancestor's `humidity_sensor_entity`, read from Home
Assistant). The class comes from the filament's material (`materials:` table: PLA low, PETG/ABS/ASA
medium, TPU/PC/PP/PET-CF high, PA*/PVA/BVOH extreme; unknown → `default_class`), overridden by the
filament extra field `hygroscopic_class`; temperature/time likewise by `drying_temp_c` /
`drying_hours`. The material recipes cite their sources in the file (Bambu Lab's material table,
Prusa's drying KB); the day/RH limits are house policy.

| `dry_state` | When |
|---|---|
| `fresh` | dried less than `fresh_days` ago |
| `ok` | within every limit |
| `due` | a day limit reached, or the storage RH above the class `max_rh` |
| `wet` | exposure ≥ limit × `wet_factor` |
| *(unknown)* | never opened and never dried per Spoolman — left untouched |

Every `check_every_min` 3d-api writes changed `dry_state` values to Spoolman and emits
`drying.due` when a spool **enters** `due` or `wet`. `due`/`wet` are sticky: only a finished
drying session (or a human editing `dry_state` in Spoolman) clears them. Spools in an open
session show as `drying` and are never flagged.

### `slots`

3d-api reads every contactable fleet printer (`fleet/printers.yaml`, access not `offline`)
READ-ONLY in the background — Snapmaker U1: one Moonraker `objects/query` of
`print_task_config` + `filament_detect`; K1 SE (rooted, Moonraker) the same query also names its
`filament_switch_sensor` objects (no CFS, so only filament present or not; on `creality-stock` one
ws:9999 listen gives the runout switch) — one request per printer every `PRINTOPS_POLL_S` seconds
(default 30, never below 10). `slots` shows that cached reading; it never contacts a printer.
Offline printers (other people's) are listed with their heads and bound spools only.

- `PRINTER` — one fleet printer (`GET /v1/printers/PRINTER`).
  `3d printops slots u1`
- `--json` — the raw API body: per slot `printer {present, material, color, vendor, sub_type, tag_uid}`, `spools [...]`, `anomalies [...]`.
  `3d printops slots --json | jq '.printers[].slots[] | select(.anomalies != [])'`

```
u1  Snapmaker U1  [full]  printing 16% u1_walls_main_v3-de0f43df5562b59c.gcode  (read 2026-10-14T20:51:31.780Z)
  T1     printer: PLA #000000 Snapmaker  |  spool 3 Elegoo PLA Black PLA #1A1A1A 830 g
  T2     printer: empty  |  no spool
  T3     printer: loaded (type unknown)  |  no spool  !unbound_filament #4
  T4     printer: PLA #FFFFFF Snapmaker  |  spool 5 Elegoo PLA White PLA #F4F4F4 610 g
```

A head the fleet marks `usable: false` is annotated `T<n> (unusable: <reason>)` and refuses spool loads.

### `anomalies`

Each reconcile pass (after every poll, and right after `slot.loaded` / `slot.unloaded` /
`slot.printer_written` / `slot.printer_write_failed` / `spool.*` events) compares each slot with the spools whose Spoolman `location` is
`slot:<printer>/<head>` (`slot:u1/T3`):

| Kind | When |
|---|---|
| `type_mismatch` | printer material ≠ spool filament material (case/space-insensitive) |
| `color_mismatch` | CIEDE2000 between the printer colour and the spool colour (filament `measured_hex`, else `color_hex` / nearest of `multi_color_hexes`) > `PRINTOPS_COLOR_DE_MAX` (default 15) |
| `tag_mismatch` | the slot read an RFID UID that is not among the spool's native Spoolman tags |
| `empty_with_spool` | the printer says the slot is empty but a spool is bound to it |
| `unbound_filament` | filament is loaded but no spool is bound to the slot |
| `multiple_spools` | two or more spools bound to one slot |
| `unusable_head` | a spool bound to a head the fleet marks `usable: false` |
| `unknown_slot` | the spool's `slot:<printer>/<head>` location names a printer or head not in the fleet |
| `printer_write_failed` | the latest head write of `spool load` (event `slot.printer_write_failed`) failed for the spool still bound there. Clears after a successful write (run the load again), when the binding changes, or — for a failed filament write — when the printer shows the spool's material and colour (set on the touchscreen). Stage `active_spool` = Moonraker's active spool could not be set (K1 SE: usage would be booked to the old spool); it is its own write, tracked apart from the head's (both can be open at once), and a successful head write does not clear it |

A new anomaly emits `anomaly.opened` (and `slot.mismatch` for the slot kinds); one that is no
longer seen is resolved by `reconcile` (`anomaly.resolved`). Printer-side kinds stay open while
the printer is unreadable. `ack` = "known, leave it" until it clears; `resolve` closes it now —
if the condition is still there, the next pass opens a new one.

- `--status S` — `open,ack` (default), `resolved`, `all`, or a comma list.
  `3d printops anomalies --status all`
- `--printer NAME` — one printer's anomalies (`fleet` = bindings to printers not in the fleet).
  `3d printops anomalies --printer u1`
- `--limit N` — newest N (default 200, max 1000).
  `3d printops anomalies --status resolved --limit 20`
- `--note TEXT` — reason stored with `ack` / `resolve` (and in the event).
  `3d printops anomalies ack 7 --note "T3 is PLA-CF on purpose"`
- `--json` — raw JSON.
  `3d printops anomalies --json | jq '.anomalies[] | select(.kind == "color_mismatch") | .evidence.delta_e2000'`

```
#4  2026-10-14T20:51:32.010Z  unbound_filament  slot:u1/T3  printer: loaded  [open]
```

### `gates`

The material gates of [`3d print-preflight`](print-preflight.md#printops-material-gates)
([#164](https://github.com/alex-mextner/3d-cli/issues/164)) read one fleet printer's PrintOps
state: fleet facts (heads, nozzles, enclosure, plates) and, per G-code tool, the spool bound to
its slot with the Spoolman filament data and its PrintOps extra fields (`nozzle_temp_min/max`,
`bed_temp_min/max`, `abrasive`, `measured_hex`), the ledger's remaining interval and the drying
assessment. Read-only, scope `read`.

- `snapshot [--out FILE]` — save every printer's state for `3d print-preflight --offline` (the
  slicer post-processing hook runs without a network). Default path `$PRINTOPS_SNAPSHOT`, else
  `~/.cache/3d-cli/printops-snapshot.json`; preflight WARNs once it is older than
  `gates.snapshot_max_age_h` (fleet/policy.yaml). Refresh after loading spools.
  `3d printops gates snapshot`
- `state PRINTER [--json]` — one printer: tool → slot → spool, remaining, drying.
  `3d printops gates state u1 --json | jq '.tools[] | {slot, spool: .spool.label}'`

REST: `GET /v1/gates/state?printer=NAME` (404 unknown printer, 503 no fleet file, 502 Spoolman),
`GET /v1/gates/snapshot` → `{version, taken_at, api, printers: {name: state}}`. State schema:
`lib/printops/gates.py`. Later slices add keys (maintenance #166, calibrations #167); a gate reads
an absent key as "not known" (UNVERIFIED).

### `fields`

`3d printops fields migrate-native [--apply] [--json] [--api URL] [--token TOKEN]` — run it once per
Spoolman after upgrading (`3d printops health` lists the leftovers as `spoolman.legacy_fields` and is
degraded until they are gone). **Dry run by default**: `3d printops fields migrate-native` prints one line
per item and writes nothing; `3d printops fields migrate-native --apply` writes (token scope `write`);
`--json` prints the report (`3d printops fields migrate-native --apply --json`). Moves:
vendor `spool_tare_g` → `empty_spool_weight`; spool `printops_slot` → `location` `slot:<printer>/<head>`;
`printops_location_id` dropped; `opened_at` → `first_used` (the earlier of the two, `adjust`);
`tag_uids` → Spoolman tags; the filament temperature ranges stay and fill an empty native
`settings_extruder_temp` / `settings_bed_temp` with their midpoint (`fill`). Per item: `copy`, `drop`
(native value already equal), `adjust`, `link`, `fill` are written in one Spoolman call that also clears the
legacy value (the reply is checked); `conflict` (a different native value, a tag held by another spool),
`invalid` and `failed` are never overwritten and make the command exit 1. A field definition is deleted only
once no item holds a value (Spoolman destroys stored values with the definition). Idempotent. REST:
`GET /v1/fields/migrate-native` (scope read, dry run) and `POST /v1/fields/migrate-native` (scope write).

`3d printops fields fill-defaults [--apply] [--json] [--api URL] [--token TOKEN]` — gives every existing
filament the default **max speed** (extra field `max_speed_mm_s`, mm/s; not the mm³/s
`max_volumetric_mm3_s`) where it is **empty**: 600 for PLA+ (material `PLA+`, or a name containing `PLA+`,
e.g. `Elegoo RAPID PLA+`), 300 for everything else. A value already there — also one typed in the Spoolman
UI, whatever the number — is never touched. **Dry run by default**: `3d printops fields fill-defaults`
prints one line per filament (id, name, material, old, new, `set`/`keep`) and writes nothing;
`3d printops fields fill-defaults --apply` writes (token scope `write`); `--json` prints the report
(`3d printops fields fill-defaults --apply --json`). Idempotent: a second `--apply` writes nothing.
Exit 1 only when a write failed. New filaments created by `spool receive` / `spool import-owned` / scan get
the same default (a `max_speed_mm_s` in the receive body wins). REST: `GET /v1/fields/fill-defaults`
(scope read, dry run) and `POST /v1/fields/fill-defaults` (scope write). Nothing in PrintOps consumes the
value yet.

## Exit codes

`0` success / healthy · `1` degraded, API error (401/403/5xx/unreachable) or a failed backup
item · `2` bad invocation (unknown option, bad scope, duplicate token name).
