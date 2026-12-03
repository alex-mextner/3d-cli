"""Command help and supported options for printer subscriptions."""
from __future__ import annotations

USAGE = """3d printer subscribe --session ID [--printer P,P] [--kinds K,K] [--min-severity LEVEL] [--note TEXT] [--json]
3d printer subscribe --session ID --printer P --once --on bed-free [--note TEXT] [--json]
3d printer unsubscribe --session ID | --id SUBID | --all
3d printer subscriptions [list] [--json]
3d printer subscriptions test PRINTER [--kind KIND] [--severity LEVEL] [--text TEXT] [--frame PATH] [--send]

  Configured critical protection runs before notification delivery, independently of Telegram
  and subscriber acknowledgement: docs/commands/printer-vision.md#pause-without-an-agent.
  Confirmed, unverified and failed native pauses must reach an already authorized user-facing
  channel even if the visual finding is a false alarm. Registered local observers report locally.
  If no registered session takes that outcome and tg_fallback is enabled, the watcher sends its
  factual notice before the private temporary agent. A private ACK is not user delivery; successful
  notices carry a receipt to avoid duplicates. This adds no messaging or printer authority.

  Alert notifications go to an AI agent first. Every `3d printer watch` and `3d printer vision`
  delivers matching events to the subscribed omp session (tg-ctl omp-live, like --steer) with
  every frame path and the instruction to open the frame, judge, and use an already authorized
  user-facing channel when the failure is real. Liveness is asked afresh before EVERY delivery and a send counts
  only with the session's acceptance receipt: a session that is not live is never sent to and
  counts as unsubscribed, and warning+ events no live subscriber took go to the printer's
  temporary omp agent (`3d printer agent --help`), which hands over to a session that
  subscribes to all kinds of that printer; an agent that fails to start is restarted silently
  (3 tries, then once more after the window), never announced to you. For ordinary detector alerts,
  when nobody can judge — no live subscriber and every agent try failed — the watcher sends ONE short
  message per incident (<= 5 lines) to the user via `tg` with the frame, if
  `watch.tg_fallback` is enabled; `watch.message_cooldown_minutes` (default 10) folds later alerts of the
  same or lower severity into one `+N more` line. No watcher restart needed: the registry is
  re-read when it changes.

subscribe (same session + printers + kinds again = update that entry; prints it):
  --session ID          omp sessionId or its prefix (survives `omp -r`), or a pid
  --printer P,P         only these printers (repeatable; default every printer)
  --kinds K,K           only these event kinds, fnmatch globs (repeatable; default every kind),
                        e.g. vision_*,printer_noodle_verdict,exception
  --min-severity LEVEL  info | warning | critical (default warning)
  --note TEXT           free text shown by `subscriptions`
  --once --on bed-free  one-shot trigger, see bed-free below (both flags together)
  --json                print the entry as JSON
  A live session subscribed to every kind of a printer at warning or lower takes over from
  its temporary agent:
  the agent is asked to send its summary (`3d printer agent handoff`) and stops.

bed-free:   `subscribe --session ID --printer P --once --on bed-free` is a ONE-SHOT trigger, not an
  event filter. When a running `3d printer watch P` sees P's job leave printing/paused for idle /
  complete / cancelled, it waits 20 s (the end macro parks the bed), runs the auto-view bed check
  (`3d printer bed status P`: with watch.bed.auto_view the bed is moved in Z only to where the whole
  plate is in view, judged, and put back; never while a job is running), sends ONE `bed_free` event
  with the verdict and the evidence frame to the session, and removes the subscription. A dead
  session keeps it armed (it counts as unsubscribed like any other). It fires on the next job end
  that this watcher sees: not for a printer that is idle already, not when no watcher runs, and
  not when `watch.min_severity` filters out the info `state` event of the job end. It is listed
  by `3d printer subscriptions` as `once, when the printer is free: bed-free` and removed by
  `unsubscribe`. One printer; --kinds is refused, --min-severity is ignored.

unsubscribe: --session ID (every entry of that session), --id SUBID, or --all.

subscriptions: each entry, whether its session is live now (tg-ctl omp-live status --json),
  and its last delivery / last error (state: ~/.local/state/3d-cli/printer-subscriptions.json).
  A dead session shows since when it is dead and is removed from the registry after
  `prune_after_days` (top-level key of subscriptions.yaml, default 3, 0 = never) with a log
  line; the last removals and the failure counters of the delivery chain per printer
  (subscriber_dead, agent_start_failed, fallback_tg_sent, ...) are listed at the end.
  An entry is flagged STALE when its session is not live or its last 5 deliveries in a row failed
  (with the failed count, the last success and the `unsubscribe --id` to remove it). A printer
  with a watcher (a camera or `watch:` settings) and no live subscriber at warning level gets a
  `warning:` line (stderr with --json); the exit code stays 0. --json adds `stale`,
  `stale_reasons`, `consecutive_failed` and `last_success` to every entry.
  `3d printers doctor PRINTER --check alert-subscribers` fails on the same condition and can
  prune the dead entries.
  test PRINTER   send one synthetic [TEST] event through the subscriptions: prints who gets
                 what (dry run); --send really delivers it to the live subscribers (never to
                 the temporary agent or tg); --kind (default vision_spaghetti), --severity
                 (default warning), --text, --frame PATH (as data.frame). Exit 1 when no
                 live subscriber took it.

Files: registry ~/.config/3d-cli/subscriptions.yaml (XDG_CONFIG_HOME honoured).

Examples:
  3d printer subscribe --session 01a12cd6 --printer u1,k1se
  3d printer subscribe --session 01a12cd6 --printer u1 --kinds 'vision_*,printer_noodle_verdict'
  3d printer subscribe --session 01a12cd6 --min-severity critical --note 'everything critical'
  3d printer subscribe --session 01a12cd6 --printer k1se --json
  3d printer subscriptions
  3d printer subscriptions --json | jq '.[] | {id, live: .live.live}'
  3d printer subscriptions test u1 --frame /tmp/u1.jpg
  3d printer subscriptions test u1 --kind printer_noodle_verdict --send
  3d printer subscriptions test k1se --kind exception --severity critical --text 'k1se: routing check'
  3d printer unsubscribe --id s1a2b3c4d5e
  3d printer unsubscribe --session 01a12cd6
  3d printer unsubscribe --all
  3d printer subscribe --session 01a12cd6 --printer u1 --once --on bed-free   # one answer when the running print is over"""

_VALUE = {"--session", "--printer", "--kinds", "--min-severity", "--note", "--id", "--kind", "--severity", "--text",
          "--frame", "--summary", "--on"}

_FLAGS = {"--json", "--all", "--send", "--once"}

_LISTS = {"--printer", "--kinds"}
