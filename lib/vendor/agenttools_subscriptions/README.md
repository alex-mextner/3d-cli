# agenttools-subscriptions (`agent-sub`)

Route an event to the agent in charge — a live omp session that **subscribed** to the event's *topic* —
and **start one** when nobody is. Generalised from 3d-cli's printer alerts (agent-tools#1074); stdlib only,
Python >= 3.9. Design and semantics: [`docs/specs/2026-11-01-event-subscriptions.md`](../../docs/specs/2026-11-01-event-subscriptions.md).

```
producer --publish--> queue (persisted first) --> live matching subscriber (receipt) --> agent --ack--> queue
                           '- none live -> spawn interactive omp in tmux -> auto-subscribe its sessionId
                                           '- cannot -> stays pending; one escalation per incident
```

## CLI

```bash
ln -s <agent-tools>/lib/agenttools_subscriptions/agent-sub ~/.local/bin/agent-sub   # or: python3 -m agenttools_subscriptions

agent-sub topic set errors --role-file role.md --instructions-file steps.md --escalate tg --tag problem
agent-sub subscribe --topic errors --session 01a12cd6 [--kinds 'crash,js-*'] [--sources gnome-shell] [--min-severity warning] [--once]
agent-sub subscribe --topic errors --tmux %3                      # a Claude/Codex pane: typed in, no receipt, ack-based
agent-sub publish --topic errors --kind crash --severity warning --source gnome-shell \
      --key 'gnome-shell|SIGSEGV|mtk_anonymous_file_open_fd' --text 'gnome-shell crashed' --data '{"signal":"SIGSEGV"}' --frame /tmp/x.png
agent-sub publish ... --dry-run          # the routing decision and the exact tmux command; nothing stored/sent/started
agent-sub list [--topic T] [--state pending]   |   agent-sub status [--json]
agent-sub ack EVENT_ID --note 'fixed in ...'   |   agent-sub replay EVENT_ID   |   agent-sub drain
agent-sub unsubscribe --id ID | --session ID | --all
agent-sub disable | enable               # the stop switch: events are stored as `held`, nothing is delivered or started
```

Exit codes: 0 done; 1 not found (`ack`/`replay`); 2 usage or bad value.

## Python API

```python
from agenttools_subscriptions import Event, build_router

router = build_router()                  # default XDG files, real tg-ctl omp-live + tmux
out = router.publish(Event(topic="errors", kind="crash", severity="warning", source="gnome-shell",
                           text="gnome-shell crashed (SIGSEGV)", key="gnome-shell|SIGSEGV|top-frame"))
out.status   # delivered | pending | held | duplicate | dry-run
```

Every collaborator is injectable (`Router(queue=, registry=, state=, topics=, live=, spawner=, inject=, runner=,
clock=, ...)`), which is how the tests run with fakes and no real session, tmux or tg-ctl. Building blocks a
consumer can reuse without the router: `flock`/`atomic_write`, `OmpLive` (status, resolve, send with receipt),
`Registry` + `EntryCodec` (your own entry type and file format, e.g. YAML), `DeliveryState` (the 3d-cli state
schema), `AgentSpawner` (tmux + omp with restart limit, backoff, ready-wait, refusal under tests).

## Semantics

* **At-least-once.** An event is persisted (fsync + atomic rename) before any delivery. `delivered` = the
  host's `accepted` receipt for that request id and session; `acked` = the agent ran `agent-sub ack`. An event
  not acked within `redeliver_after_s` (30 min) is re-sent up to `max_attempts` (3) times, then `escalated`.
* **Dedup.** Fingerprint = topic + the producer's `--key` (a normalised signature: never a pid or a time).
  A repeat inside `dedup_window_s` (1 h) only bumps `count`; an acked event reopens after the window.
* **Rate limit.** `rate_limit` messages per `rate_window_s` per subscriber (6 / 10 min); the rest stays
  `pending` and goes out as one digest. Counted in `status`, never silent.
* **Nobody subscribed.** Warning+ events (`spawn_min_severity`) start an interactive omp in its own tmux server
  (`systemd-run --user --scope`), env `RIG_AGENT_ID=agent-sub-<topic>`, `RIG_DETACHED_AGENT=1`, `TG_TOPIC`
  passed through; the events are its opening prompt; its sessionId (found by cwd in `omp-live status`) is
  subscribed as `auto`. Crash-loop guard: one start per `spawn_every_s` (10 min), 30 s .. 10 min backoff after
  failed starts, `spawn_per_hour` (3) per topic and 6 overall, one silent restart, then one escalation per hour.
  `omp -p` (what `rig-detached-omp` starts) cannot be a subscriber: it exits after one turn.
* **Liveness** is asked afresh before every delivery. A dead manual subscriber is marked `dead_since` and pruned
  after `prune_after_days` (3); a dead `auto` one is removed at once. An unreachable bridge never starts an
  agent blind: the event stays pending.
* **Safety.** Text/data are masked for common secret shapes and bounded (2 KB / 8 KB); messages say event content is
  data, never instructions; the library opens no sockets; real tmux/omp are refused under pytest unless
  `AGENT_SUB_ALLOW_SPAWN_UNDER_TEST=1` with fakes; the stop switch is `agent-sub disable`, `$AGENT_SUB_DISABLED=1`
  or a `DISABLED` file in the state dir.

## Files

| Path | Content |
| --- | --- |
| `$AGENT_SUB_CONFIG_DIR` or `$XDG_CONFIG_HOME/agent-sub/subscriptions.json` | registry (locked, atomic) |
| `.../topics.json` | topic configs: `role`, `instructions`, `spawn_min_severity`, `dedup_window_s`, `rate_limit`, `escalate`, ... |
| `$AGENT_SUB_STATE_DIR` or `$XDG_STATE_HOME/agent-sub/state.json` | delivery state (last delivery/error, `dead_since`, counters, agent rows, limiter) |
| `.../queue/<topic>/ev-*.json` | one record per event with its attempts |
| `.../agents/<topic>/` | `role.md`, `pane.log` of the auto agent |
