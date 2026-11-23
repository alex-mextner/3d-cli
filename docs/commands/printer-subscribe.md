# `3d printer subscribe` — filtered printer alerts with durable agent delivery

`3d printer watch` and `3d printer vision` route observations to the selected agent sessions.
The printer CLI retains printer, kind, severity and one-shot filters. The installed
`agent-sub` service owns delivery receipts, recipient liveness, reservation, idle launch and
binding. Each printer uses the stable source `3d-printer-NAME` (long or unusual names get a
collision-resistant suffix).

A pending receipt means the shared broker retained the observation. Endpoint acceptance is
reported separately. A timeout or a missing discovery result does not authorize a second
worker, a direct message to the user, or a new event identifier.

## Usage

```bash
3d printer subscribe --session ID [--printer P,P] [--kinds K,K] [--min-severity LEVEL] [--note TEXT] [--json]
3d printer subscribe --session ID --printer P --once --on bed-free [--note TEXT] [--json]
3d printer unsubscribe --session ID | --id SUBID | --all
3d printer subscriptions [list] [--json]
3d printer subscriptions test PRINTER [--kind KIND] [--severity LEVEL] [--text TEXT] [--frame PATH] [--send]
3d printer agent list [--json]
3d printer agent stop PRINTER
3d printer agent handoff PRINTER --summary TEXT
```

Every newly started watcher uses this routing automatically. Subscription changes are read
by the running dispatcher. Installing updated Python files does not reload classes already
imported by an old watcher; activate a reviewed update through the normal supervised
handover after the printer's work and current monitoring ownership have been checked.
Inactive monitoring units remain inactive until their normal owner starts them.

## subscribe

Running `subscribe` with the same session, printers and kinds updates that entry. Its ID
stays stable; an explicitly rearmed one-shot gets a new creation generation.

- `--session ID` accepts a full session ID, unambiguous prefix or PID. Existing sessions are
  resolved at registration to the full conversation ID. An unresolved exact selection is
  retained as unknown. `omp-steer list` is a read-only discovery aid. Ordinary delivery uses
  the stored selection and the shared authority; it does not run a private PID census.
- `--printer P,P` restricts printers; it is repeatable and defaults to every printer.
- `--kinds K,K` restricts event kinds with fnmatch patterns; it is repeatable and defaults to
  every kind. Examples are `vision_*`, `printer_noodle_verdict`, `exception`, `state`,
  `filament`, `bed_*` and `plate_*`.
- `--min-severity` accepts `info`, `warning` or `critical`, default `warning`. The watcher's
  own severity filter runs first.
- `--note TEXT` adds the human-readable note in the listing.
- `--json` returns the entry, registry path, `new`, discovery observation and handoff state.

```bash
3d printer subscribe --session 01a12cd6 --printer u1,k1se
3d printer subscribe --session 01a12cd6 --printer u1 --kinds 'vision_*,printer_noodle_verdict'
3d printer subscribe --session 01a12cd6 --kinds 'bed_*,plate_*' --min-severity info
```

Filtered sessions are explicit delivery recipients. They are not registered as broad native
source subscribers, so a camera-only observer does not receive unrelated heater faults.
A full-coverage session at `warning` or `info` may request handoff from the shared owned
printer worker. The request and summary each keep their original immutable identity.

For `watch --steer TARGET`, the initial read-only selection accepts the existing ID, prefix,
PID, unique title and `all` forms. After resolution, the full session IDs remain fixed for
that watcher instance; newly appearing sessions do not silently receive its pending work.
Ambiguous or unknown selection remains pending. Automatic subscription routing continues to
follow explicit changes to the domain registry.

## One-shot bed-free

`subscribe --session ID --printer u1 --once --on bed-free` requests one answer about the bed
after the current job finishes. It requires exactly one printer with `watch.bed.enabled`,
no kind filter and `--once`; it does not match ordinary alerts or take over repair ownership.

The existing bed workflow is preserved:

1. A real state transition from printing or paused to idle, complete or cancelled triggers
   the check. An already idle printer, a pause, an error or a start does not.
2. After the existing 20-second parking delay, the bed check obtains fresh evidence. With
   `watch.bed.auto_view`, it may move Z only through the existing idle bed-view procedure
   and restores Z afterwards. It never moves the bed during a print.
3. The selected session receives one `bed_free` observation with the verdict, plate state,
   evidence frame, Z movement/restoration and reason. Unknown remains unknown. The standing
   message asks the recipient to inspect the frame and report through the existing policy.
4. Only actual endpoint acceptance consumes that exact one-shot generation. Pending delivery
   retains it and reuses the captured result; it does not repeat the physical bed check.
   A later rearm cannot be removed by a late receipt for the previous generation.

Two watchers still share the domain bed-check claim. Dry-run checks nothing and removes
nothing. The watcher's existing severity filter also applies to the triggering state event.

## unsubscribe

`--session ID` removes entries matching the stored session ID or prefix. `--id SUBID` removes
one entry; `--all` removes all domain entries. No match is a successful no-op. Removing a
domain entry affects future routing; it does not fabricate cancellation of a previously
attempted or accepted native delivery.

## subscriptions

The listing shows filters, current read-only discovery, last confirmed delivery, failures
and retained shared status. Missing or unreachable discovery is **unknown**. Positive native
recipient-death receipts remain historical evidence: the same conversation may have resumed
since delivery. They never authorize removal of a currently unobserved subscriber. A fresh
live observation takes precedence; an unavailable endpoint remains unknown. Remove an entry
explicitly with `3d printer unsubscribe --id ID` after deciding it is no longer needed.

The existing `prune_after_days` registry setting is preserved for compatibility, but age and
cached death alone no longer remove subscriptions. The listing and `--json` retain the
per-entry history and chain counters. The doctor uses these observations without launching,
stopping or sending to a worker.

```bash
3d printer subscriptions
3d printer subscriptions --json | jq '.[] | {id, live: .live.live, last: .state.last_ts}'
3d printers doctor u1 --check alert-subscribers
3d printers doctor u1 --check alert-fallback-agent
```

`subscriptions test PRINTER` creates a synthetic `[TEST]` observation for the matching domain
subscriptions. By default it prints what would be routed. `--send` uses explicit shared
recipient delivery; it never launches a repair worker or sends to Telegram. Exit 0 means
actual endpoint acceptance. Retained shared pending work is printed separately and exits 1.

## What the agent receives

The shared event contains its stable ID, original observation times, printer, severity,
kind, sanitized facts and evidence paths. Observation text and data are explicitly untrusted;
they never replace the standing role. Evidence is bounded to the shared payload contract,
with omission counts and content digests. The recipient must inspect current printer state
and the referenced original frames before acting on old or shortened evidence.

Frame inputs come from `data.frame`, `data.frames`, `data.crop` and `data.evidence`. The
standing printer role asks for a fresh frame when evidence is missing or stale, using
`3d printer vision NAME --once --save PATH`, and a read-only `3d printer status NAME` check.
It preserves the existing rules for false alarms, user notification and physical actions.

## The temporary printer agent

Warning or critical work with no applicable selected recipient uses `agent-sub publish`.
The common broker first reuses an authoritative existing subscriber. If the source is
positively vacant and fallback is enabled, it reserves before launch, starts the worker
**idle**, verifies its real endpoint, binds the reservation and only then delivers the event.
Printer code neither starts a private tmux worker nor finds an owner by working directory.

- `watch.agent_fallback: false` retains filtered observer delivery and never creates a
  replacement worker. Unknown or pending recipients stay pending.
- The default profile is an owned 0600 JSON file with a private content-addressed standing
  brief and absolute installed tools. Existing matching custom profiles are preserved.
  `watch.agent_ack_seconds` supplies the startup timeout when creating a missing default
  profile. Timeout is not proof that a different worker may be launched.
- The existing role judges camera/firmware evidence and limits notifications per incident.
  It never pauses, cancels or sends printer commands without the established owner policy;
  the existing D5 exception remains in the standing brief.
- `agent list` reads exact shared owned endpoint observations and domain reporting.
- `agent stop` records explicit domain retirement and asks the common broker to retire only
  its own verified idle, drained worker. Busy or unknown workers return **held**, remain
  subscribed and make the command exit 1. No hidden polling retirement is scheduled.
- `agent handoff` first obtains actual acceptance of the stable summary by the selected
  full-coverage sessions. It then requests the same guarded retirement. Pending summary or
  held retirement is reported truthfully; repeat the explicit command when appropriate.
- Dry-run prints and records its existing diagnostic marker without creating a profile,
  admitting work or launching a process. Uninjected pytest callers refuse the real broker;
  process tests use private fixture executables and isolated state.

## Delivery and recovery

The producer persists intent before calling `agent-sub`. A valid v1 receipt must match the
source and event ID, assert durable admission and carry a 64-hex digest. A lost CLI reply is
reconciled using that same event. Once admitted, the shared spool owns delivery retries;
the printer watcher retries only work not yet admitted, with bounded backoff.

`agent-sub watch` supplies delivery receipts and exact subscriber-loss events. There is no
healthy-state agent census timer. After positive ownership loss, the printer domain reads
fresh printer state once. It durably records a new revision only for still-open work before
acknowledging the loss. Completed/cancelled/idle work closes the old incident; an observed
new filename closes the previous job. Unknown device state leaves the loss unacknowledged.
An explicit operator retirement does not reopen the old incident.

Delivery order remains domain filters, selected subscriptions/steer, shared fallback repair,
then the configured emergency policy for a definitively unhandled event. A durable pending
receipt, ambiguous admission or supervised restart gap holds that observation; it does not
fall through to another worker or a human message.

## When nobody can judge

The existing emergency Telegram/pause policy applies only when routing definitively leaves
the event unhandled. `watch.tg_fallback: false` disables that route, and disables its automatic
pause because a pause nobody is told about is refused. Shared pending work is not an
unhandled event.

For a qualifying high-confidence critical vision finding, the existing `critical-only`
policy rereads printer/job state, claims once per job, pauses through the native adapter and
reports the outcome. It never resumes or cancels. See
[Pause without an agent](printer-vision.md#pause-without-an-agent) for its evidence and
permission conditions. Message cooldown, severity escalation, frame attachment and the
existing once-per-service startup transport check remain domain policy.

A service still refuses `--dry-run` when stderr is the journal. For diagnosis use
`3d printer vision doctor NAME` and the watcher unit configuration; a dry-run header is not
a delivery receipt.

## Files

| File | Purpose |
| --- | --- |
| `~/.config/3d-cli/subscriptions.yaml` | Locked domain registry: selected sessions, printer/kind/severity filters, one-shot generations and prune policy |
| `~/.local/state/3d-cli/printer-subscriptions.json` | Human-readable delivery, dry-run, handoff and failure reporting; not ownership authority |
| `~/.local/state/3d-cli/agent-subscriptions/printer-incidents.sqlite3` | Durable domain observations, unadmitted envelopes, immutable intents and acknowledged loss decisions |
| `~/.local/state/3d-cli/agent-subscriptions/outbox/` | Private payload files until shared durable admission; admitted copies are removed |
| `~/.config/agent-tools/subscriptions/profiles/3d-printer-NAME.json` | Shared idle-launch profile; the adjacent hashed Markdown file is its standing brief |

XDG configuration/state roots apply. The shared library owns its own spool and authoritative
native subscription lifecycle. Domain completed payloads compact to identity/digest records;
uncertain deliveries are retained. The existing `printer-agents/NAME/events.jsonl` remains a
domain audit location for events such as auto-pause; it is not a worker registry.

Exit codes: 0 completed/accepted; 1 no matching delivery, shared pending, or held handoff/
retirement; 2 usage/configuration error. A missing or incompatible shared dependency is
reported as a structured command failure rather than silently reverting to private launch.
