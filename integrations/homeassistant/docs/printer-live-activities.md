# Printer Live Activities

The observer displays an existing print on Ultra's current iPhone. It never starts,
pauses, resumes, cancels, or otherwise controls a printer.

- U1: tag `home-snapmaker-u1`; K1 SE: `home-creality-k1-se`.
- Target: `notify.mobile_app_echowhiskey536`, verified against the current iPhone's
  push-to-start registration. No other phone or notification group is targeted.
- Status comes from the raw source, so retained template attributes cannot mask
  a disconnected printer. Percentage and approximate minutes remaining come from
  the existing canonical `sensor.printer_*` entities, matching the dashboard.
- Start/update uses `live_update: true` and the same tag. Completion, cancellation,
  or inactivity sends `clear_notification`. Printing or paused telemetry can open a
  new activity, including after reconnect. Error is shown only for a tracked job
  whose offline grace has not expired.
- Progress crossing a 5% bucket, a state change, or a changed job updates immediately.
  A 15-minute heartbeat keeps a quiet printing job fresh. Paused/error states have no endless heartbeat.
- A lost connection shows “Офлайн”; after five continuous minutes it requests closure.
  The first outage timestamp and input-datetime deadline survive unknown/unavailable
  transitions, restart and automation reload. Recovery resets the outage clock even
  when an offline notification failed. K1 connectivity uses its existing online sensor.
- Terminal states persist a pending clear before transport and make at most three total attempts,
  at least one minute apart. Exhaustion records attempted delivery, never an acknowledgment.
  A new active job supersedes old retries; stale deadlines cannot clear it.
- Restored input-text helpers keep the last signature and send time across HA restarts.
  A short SHA-256 job identifier avoids exposing filenames and bounds helper size.
- The lock-screen body and Dynamic Island use real progress; unknown progress is
  omitted, checked against upstream telemetry before accepting canonical fallback zeros.
  Remaining time is approximate. A tap opens `/3d-printers/overview`.

Requires Home Assistant 2026.7+, a supported Companion app, and iOS 17.2+ with
Live Activities enabled. iOS controls activity lifetime and delivery. A successful
HA service call is not visual confirmation; a returned per-tag token confirms
the current iPhone accepted the activity registration.

## Scoped deployment

For the 2026-12-07 rollout, use the reviewed, published commit from
`release/live-activities-20261207`. The command defaults to `origin/main` when
`--ref` is omitted, even inside a backport checkout. Always pin the approved SHA.

From the reviewed `3d-cli` checkout, replace the placeholder with the full published
commit SHA recorded in the release PR. The checkout must be clean and checked out
at that exact SHA; fetching it alone does not change the running implementation.
The explicit launcher selects the reviewed CLI, while `--source` selects its deployment
content. Then run the read-only deployment plan:

```bash
la_source_checkout="$(git rev-parse --show-toplevel)"
la_release_ref='REPLACE_WITH_REVIEWED_PUBLISHED_40_CHARACTER_SHA'
git -C "$la_source_checkout" fetch origin "$la_release_ref"
"$la_source_checkout/bin/3d" ha deploy --dry-run --host ultra@odroidn2 \
  --ha-dir /home/ultra/homeassistant \
  --source "$la_source_checkout" --ref "$la_release_ref"
```

Proceed only when the plan adds this package and its documentation links plus the
source pin/manifest bookkeeping. Existing vendor pins, Compose configuration,
camera resources and service definitions must remain unchanged; no service
recreation or unrelated file updates may appear. Reconcile any concurrent source
change before proceeding. Confirm that no other owner's `3d-deploy/*` PR is open,
since the deployment tool supersedes older deployment PRs.

Apply the same inspected commit without changing either variable:

```bash
"$la_source_checkout/bin/3d" ha deploy --host ultra@odroidn2 \
  --ha-dir /home/ultra/homeassistant \
  --source "$la_source_checkout" --ref "$la_release_ref"
```

The tool performs its normal backup, configuration validation, targeted reload,
post-check and rollback gates. Its targeted reloads include
`input_datetime`, `input_text`, `script`, and `automation`, in the tool's sorted order.
After all reloads finish, calling `script.printer_publish_live_activity` once for each
printer is required to reconcile existing jobs with the new script. This observer call
has no device-control actions. Each printer is isolated from the other's service errors.
Do not start a physical print for verification. Do not edit `.storage`.

Official API: https://companion.home-assistant.io/docs/notifications/live-activities/

During a brief telemetry or template reload gap, the card can show “Офлайн” and then
recover. The date helper uses local wall time: during the annual repeated DST hour,
a deadline can fall back to the next 15-minute reconciliation. A hard crash before
HA persists restore data can lose the most recent helper update.
