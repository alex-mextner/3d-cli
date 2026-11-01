"""The router: persist an event, deliver it to live subscribers, or start one that subscribes itself.

``publish`` is the one entry point producers use (importable, or through ``agent-sub publish``)::

    event -> sanitize -> kill switch? -> queue (dedup by fingerprint) -> live matching subscribers
          -> none live: spawn an interactive omp (claim + backoff + caps) and subscribe it
          -> nothing possible: the event stays ``pending`` and ``drain`` retries; one escalation per incident

Delivery is AT-LEAST-ONCE: ``delivered`` means a host receipt, ``acked`` means the agent said it handled
the event (``agent-sub ack``); an event not acked within ``redeliver_after_s`` is sent again up to
``max_attempts`` times and then escalated. Liveness is asked afresh before every delivery.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import paths, policy
from .eventqueue import ACKED, DELIVERED, ESCALATED, HELD, PENDING, EventQueue, Record
from .message import render
from .model import Event, Subscription, severity_rank
from .omp_live import OmpLive
from .registry import Registry, make_subscription
from .sanitize import MAX_KEY, MAX_TEXT, clip, mask_secrets, sanitize_data
from .spawner import AgentSpawner, AgentUnavailable, SpawnRefused
from .state import DeliveryState, iso
from .topics import SAFETY_FOOTER, TopicConfig, Topics

SENT, LIMITED, FAILED = "sent", "limited", "failed"
Injector = Callable[[str, str], Tuple[bool, str]]


def _stderr(msg: str) -> None:
    print(f"agent-sub: {msg}", file=sys.stderr, flush=True)


def _tmux_injector(target: str, text: str) -> Tuple[bool, str]:
    """Type ``text`` into a tmux pane with agenttools_tmux_inject (no receipt: at-least-once via ack)."""
    lib = str(Path(__file__).resolve().parent.parent)
    if lib not in sys.path:
        sys.path.insert(0, lib)
    from agenttools_tmux_inject import inject
    result = inject(target, text)
    return bool(result.ok), str(getattr(result, "error", "") or getattr(result, "message", "") or "")


@dataclass
class Outcome:
    """What ``publish`` did with one event."""

    event_id: str
    status: str   # delivered | pending | held | duplicate | acked | dry-run
    detail: str = ""


def prepare(event: Event, now: float) -> Event:
    """The event with secrets masked and every field bounded (the library's last line of defence)."""
    return Event(topic=event.topic, kind=clip(mask_secrets(event.kind), 80), severity=event.severity,
                 source=clip(mask_secrets(event.source), 120), text=clip(mask_secrets(event.text), MAX_TEXT),
                 data=sanitize_data(event.data), ts=event.ts or now, key=clip(event.key, MAX_KEY),
                 frames=tuple(clip(f, 400) for f in event.frames[:8]))


class Router:
    def __init__(self, *, queue: EventQueue, registry: Registry[Subscription], state: DeliveryState,
                 topics: Topics, live: OmpLive, spawner: AgentSpawner, inject: Injector = _tmux_injector,
                 runner: Callable[..., Any] = subprocess.run, clock: Callable[[], float] = time.time,
                 dry_run: bool = False, log: Callable[[str], None] = _stderr,
                 kill_switch: Callable[[], bool] = paths.kill_switch_on) -> None:
        self.queue, self.registry, self.state, self.topics = queue, registry, state, topics
        self.live, self.spawner, self.inject, self.runner = live, spawner, inject, runner
        self.clock, self.dry_run, self.log, self.kill_switch = clock, dry_run, log, kill_switch

    # ---- publish -----------------------------------------------------------------------------
    def publish(self, event: Event, *, wait: bool = True) -> Outcome:
        """Persist ``event`` and try to deliver it. ``wait`` lets a one-shot producer wait (bounded) for a
        freshly started agent; without it a spawn is left to ``drain``."""
        now = self.clock()
        event = prepare(event, now)
        cfg = self.topics.get(event.topic)
        if self.dry_run:
            return self.plan(event, cfg)
        held = self.kill_switch()
        rec, is_new = self.queue.add_or_bump(event, now, cfg.dedup_window_s, state=HELD if held else PENDING)
        if held:
            return Outcome(rec["id"], HELD, "kill switch is on: the event is stored, nothing is delivered")
        if not is_new and rec.get("state") != PENDING:
            return Outcome(rec["id"], "duplicate", f"seen {rec.get('count', 1)} times; state {rec.get('state')}")
        self.deliver_topic(event.topic, wait=wait)
        return self._outcome(rec["id"])

    def _outcome(self, event_id: str) -> Outcome:
        rec = self.queue.get(event_id) or {}
        attempts = rec.get("attempts") or [{}]
        return Outcome(event_id, str(rec.get("state", "?")), str(attempts[-1].get("detail", "")))

    # ---- delivery ----------------------------------------------------------------------------
    def _subscribers(self, topic: str) -> List[Subscription]:
        try:
            return [s for s in self.registry.load() if s.topic == topic]
        except Exception as exc:  # a broken registry must not lose events: they stay pending
            self.log(f"{exc}")
            return []

    def _hosts(self, subs: Sequence[Subscription]) -> Tuple[Optional[List[Dict[str, Any]]], str]:
        if not any(s.session for s in subs):
            return [], ""
        try:
            return self.live.sessions(), ""   # asked afresh for EVERY delivery: never a cached "live"
        except Exception as exc:
            return None, str(exc)

    @staticmethod
    def _events_of(recs: Sequence[Record]) -> List[Event]:
        return [Event.from_json(r["event"]) for r in recs]

    def deliver_topic(self, topic: str, *, wait: bool = True, reminder: int = 0) -> None:
        """Deliver every pending event of ``topic``: to matching live subscribers, else start an agent."""
        cfg = self.topics.get(topic)
        pending = self.queue.list(topic, [PENDING])
        if not pending:
            return
        reached, covered = self._deliver_to_subscribers(cfg, pending, reminder)
        rest = [r for r in pending if r["id"] not in reached]
        if rest and not covered:
            self._spawn(cfg, rest, wait)

    def _deliver_to_subscribers(self, cfg: TopicConfig, pending: Sequence[Record],
                                reminder: int) -> Tuple[set, bool]:
        """-> (ids of the records a subscriber took, whether a live subscriber covered the topic)."""
        subs = self._subscribers(cfg.name)
        hosts, err = self._hosts(subs)
        reached: set = set()
        covered = False   # a live subscriber matched (even if rate limited): no agent is started
        for sub in subs:
            mine = [r for r in pending if sub.matches(Event.from_json(r["event"]))]
            if not mine:
                continue
            status = self._send(sub, mine, cfg, hosts, err, reminder)
            # an unreachable bridge also counts: with no way to tell who is live, never start a second agent blind
            covered = covered or status in (SENT, LIMITED) or hosts is None
            if status == SENT:
                reached |= {r["id"] for r in mine}
                self._after_send(sub, mine)
        return reached, covered

    def _after_send(self, sub: Subscription, recs: Sequence[Record]) -> None:
        self._mark(recs, DELIVERED, f"delivered to {sub.target}")
        if sub.once:
            self.registry.remove(lambda s: s.id == sub.id)

    def _mark(self, recs: Sequence[Record], state: str, detail: str) -> None:
        now = self.clock()

        def change(rec: Record) -> None:
            rec["state"] = state
            rec["delivered_ts"] = now
            rec["attempts"] = [*rec.get("attempts", []), {"ts": now, "ok": True, "detail": detail}]

        for r in recs:
            self.queue.update(r["topic"], r["id"], change)

    def _send(self, sub: Subscription, recs: Sequence[Record], cfg: TopicConfig,
              hosts: Optional[List[Dict[str, Any]]], err: str, reminder: int) -> str:
        """One message with ``recs`` to one subscriber -> SENT | LIMITED | FAILED (failures are recorded)."""
        now = self.clock()
        if not self._admit(sub, cfg, now):
            self.state.bump(cfg.name, "rate_limited", len(recs))
            return LIMITED
        text = render(recs, cfg, header=f"[agent-sub {cfg.name} -> subscriber {sub.id}]", unsubscribe=sub.id,
                      reminder=reminder)
        try:
            detail = self._transmit(sub, text, hosts, err)
        except _Dead as dead:
            self._fail(sub, recs, str(dead), "subscriber_dead", dead=True)
            return FAILED
        except _Unreachable as exc:
            self._fail(sub, recs, str(exc), "subscriber_unreachable")
            return FAILED
        except Exception as exc:
            self._fail(sub, recs, str(exc), "subscriber_send_failed")
            return FAILED
        kinds = [Event.from_json(r["event"]).kind for r in recs]
        self.state.record_delivery(sub.id, scope=cfg.name, kinds=kinds, count=len(recs), now=now, ok=True, detail=detail)
        return SENT

    def _admit(self, sub: Subscription, cfg: TopicConfig, now: float) -> bool:
        def change(data: Dict[str, Any]) -> bool:
            row = data["limiter"].setdefault(f"{cfg.name}:{sub.id}", {})
            return policy.delivery_budget(row, now, cfg.rate_limit, cfg.rate_window_s)

        got = self.state.update(change)
        return True if got is None else bool(got)   # an unusable state file never mutes an agent

    def _transmit(self, sub: Subscription, text: str, hosts: Optional[List[Dict[str, Any]]], err: str) -> str:
        if sub.tmux:
            ok, why = self.inject(sub.tmux, text)
            if not ok:
                raise RuntimeError(f"tmux inject into {sub.tmux} failed: {why}")
            return f"tmux {sub.tmux}"
        if hosts is None:
            raise _Unreachable(err)
        try:
            host = OmpLive.resolve(sub.session, hosts, titles=False)[0]
        except RuntimeError as exc:
            raise _Dead(str(exc)) from exc
        self.state.mark_live(sub.id)
        self.live.send(host, text)
        return f"session {host.get('sessionId')} pid {host.get('pid')}"

    def _fail(self, sub: Subscription, recs: Sequence[Record], why: str, counter: str, *, dead: bool = False) -> None:
        now = self.clock()
        self.log(f"{sub.id} ({sub.target}): {why}")
        self.state.record_delivery(sub.id, scope=sub.topic, kinds=[], count=len(recs), now=now, ok=False, detail=why)
        self.state.bump(sub.topic, counter, len(recs))
        if dead:
            self.state.mark_dead(sub.id, now)
            if sub.auto:  # an auto agent that is gone is removed at once: nobody will ever resume it by id
                self.registry.remove(lambda s: s.id == sub.id)
                self.log(f"removed the dead auto subscriber {sub.id}")

    # ---- spawn -------------------------------------------------------------------------------
    def _spawn_allowed(self, cfg: TopicConfig, now: float) -> Optional[str]:
        """None when a start is allowed, else why not (per-topic and global hourly caps)."""
        agents = self.state.read()["agents"]
        topic_n = policy.spawns_last_hour(agents.get(cfg.name, {}).get("spawns", []), now)
        if cfg.spawn_per_hour and topic_n >= cfg.spawn_per_hour:
            return f"{topic_n} agent(s) already started for {cfg.name} in the last hour (cap {cfg.spawn_per_hour})"
        glob_n = policy.spawns_last_hour(agents.get("*", {}).get("spawns", []), now)
        if glob_n >= policy.GLOBAL_SPAWNS_PER_HOUR:
            return f"{glob_n} agents started in the last hour across topics (cap {policy.GLOBAL_SPAWNS_PER_HOUR})"
        return None

    def _note_spawn(self, topic: str, now: float) -> None:
        def change(data: Dict[str, Any]) -> None:
            for scope in (topic, "*"):
                row = data["agents"].setdefault(scope, {})
                row["spawns"] = policy.record_spawn(row.get("spawns", []), now)

        self.state.update(change)

    def spec_for(self, cfg: TopicConfig, recs: Sequence[Record]) -> Dict[str, Any]:
        """role/prompt/frames/env of a new agent for ``recs`` (also what a dry run prints)."""
        frames = list(dict.fromkeys(f for e in self._events_of(recs) for f in e.frames if Path(f).is_file()))
        env = {k: os.environ[k] for k in cfg.pass_env if os.environ.get(k)}
        env.update(RIG_AGENT_ID=f"agent-sub-{cfg.name}", RIG_DETACHED_AGENT="1")
        role = (cfg.role.strip() + "\n\n" if cfg.role.strip() else "") + SAFETY_FOOTER + "\n"
        prompt = render(recs, cfg, header=f"[agent-sub {cfg.name} -> new agent]")
        return {"role_text": role, "prompt": prompt, "frames": frames, "extra_env": env}

    def _spawn(self, cfg: TopicConfig, recs: Sequence[Record], wait: bool) -> None:
        eligible = [r for r in recs if severity_rank(Event.from_json(r["event"]).severity)
                    >= severity_rank(cfg.spawn_min_severity)]
        if not eligible:
            return   # below the spawn threshold: queued, delivered to any later subscriber
        if not wait:
            return   # a one-shot producer that does not wait: `drain` starts the agent
        now = self.clock()
        why = self._spawn_allowed(cfg, now)
        if why:
            self.state.bump(cfg.name, "spawn_capped")
            self._escalate(cfg, f"no agent started for {len(eligible)} {cfg.name} event(s): {why}")
            return
        self.spawner.start_every_s = cfg.spawn_every_s
        try:
            host, started = self.spawner.ensure(cfg.name, **self.spec_for(cfg, eligible))
        except SpawnRefused as exc:
            self.log(str(exc))
            return
        except AgentUnavailable as exc:
            self.state.bump(cfg.name, exc.counter)
            self.spawner.record_error(cfg.name, str(exc))
            self._escalate(cfg, f"no agent could take {len(eligible)} {cfg.name} event(s): {exc}")
            return
        except RuntimeError as exc:   # omp-live could not say who is live: nothing is started blind
            self.state.bump(cfg.name, "subscriber_unreachable")
            self.log(f"{cfg.name}: {exc}; the events stay pending")
            return
        if started:
            self._note_spawn(cfg.name, now)
        self._adopt(cfg, eligible, host, started)

    def _adopt(self, cfg: TopicConfig, recs: Sequence[Record], host: Dict[str, Any], started: bool) -> None:
        """Subscribe the (new or already running) agent session and hand it the events."""
        sub, _ = self.registry.put(make_subscription(topic=cfg.name, session=str(host.get("sessionId")),
                                                     auto=True, note="auto-started agent", created=iso(self.clock())))
        if started:   # the events were its opening prompt
            self._mark(recs, DELIVERED, f"opening prompt of the new agent {sub.session}")
            self.state.record_delivery(sub.id, scope=cfg.name, kinds=[e.kind for e in self._events_of(recs)],
                                       count=len(recs), now=self.clock(), ok=True, detail=f"session {sub.session}")
        elif self._send(sub, recs, cfg, [host], "", 0) == SENT:
            self._after_send(sub, recs)
        self.spawner.record_success(cfg.name, [e.kind for e in self._events_of(recs)])

    def _escalate(self, cfg: TopicConfig, text: str, *, every_s: float = policy.HOUR_S) -> None:
        """Tell the human once per incident (``every_s``): the topic's escalate command, else the log."""
        self.log(f"ESCALATION [{cfg.name}]: {text}")
        if not cfg.escalate or not self.state.claim_warning(f"escalate:{cfg.name}", self.clock(), every_s):
            return
        try:
            self.runner([*cfg.escalate, f"agent-sub {cfg.name}: {text}"], text=True, capture_output=True, timeout=60)
        except Exception as exc:
            self.state.release_warning(f"escalate:{cfg.name}")
            self.log(f"escalation command failed: {exc}")

    # ---- ack / replay / drain ----------------------------------------------------------------
    def ack(self, event_id: str, note: str = "") -> Optional[Record]:
        rec = self.queue.get(event_id)
        if rec is None:
            return None
        now = self.clock()

        def change(r: Record) -> None:
            r.update(state=ACKED, acked_ts=now, ack_note=mask_secrets(note)[:MAX_TEXT])

        self.queue.update(rec["topic"], rec["id"], change)
        return self.queue.get(rec["id"])

    def replay(self, event_id: str, *, wait: bool = True) -> Optional[Outcome]:
        """Deliver an event again (back to ``pending``): the audit trail keeps every earlier attempt."""
        rec = self.queue.get(event_id)
        if rec is None:
            return None
        self.queue.update(rec["topic"], rec["id"], lambda r: r.update(state=PENDING))
        self.deliver_topic(rec["topic"], wait=wait)
        return self._outcome(rec["id"])

    def drain(self) -> List[str]:
        """Retry pending events, re-send unacked ones, escalate exhausted ones, prune full queues.
        Returns the log of what it did (also logged)."""
        done: List[str] = []
        now = self.clock()
        for topic in sorted({r["topic"] for r in self.queue.list(states=(PENDING, DELIVERED))}):
            cfg = self.topics.get(topic)
            for rec in self.queue.list(topic, [DELIVERED]):
                done += self._redeliver_or_escalate(cfg, rec, now)
            self.deliver_topic(topic)
        for topic in sorted({r["topic"] for r in self.queue.list()}):
            for gone in self.queue.prune(topic, self.topics.get(topic).queue_max_events):
                done.append(f"pruned acked event {gone} from the full {topic} queue")
                self.log(done[-1])
        return done

    def _redeliver_or_escalate(self, cfg: TopicConfig, rec: Record, now: float) -> List[str]:
        if now - float(rec.get("delivered_ts", now)) < cfg.redeliver_after_s:
            return []
        sent = sum(1 for a in rec.get("attempts", []) if a.get("ok"))
        if sent >= cfg.max_attempts:
            self.queue.update(rec["topic"], rec["id"], lambda r: r.update(state=ESCALATED))
            self._escalate(cfg, f"event {rec['id']} was delivered {sent} times and never acknowledged")
            return [f"escalated {rec['id']}"]
        self.queue.update(rec["topic"], rec["id"], lambda r: r.update(state=PENDING))
        self.deliver_topic(cfg.name, reminder=sent)
        return [f"re-sent {rec['id']} (reminder {sent})"]

    # ---- dry run -----------------------------------------------------------------------------
    def plan(self, event: Event, cfg: TopicConfig) -> Outcome:
        """What ``publish`` WOULD do, from real liveness only: nothing is stored, sent or started."""
        rec: Record = {"id": "ev-dry-run", "topic": event.topic, "event": event.to_json(), "count": 1}
        subs = [s for s in self._subscribers(event.topic) if s.matches(event)]
        hosts, err = self._hosts(subs)
        lines: List[str] = []
        live_subs: List[Subscription] = []
        for sub in subs:
            text = f"unknown: {err}" if hosts is None and sub.session else self._live_text(sub, hosts or [])
            if text in ("live", "tmux pane (no liveness receipt)"):
                live_subs.append(sub)
            lines.append(f"subscriber {sub.id} ({sub.target}): {text}")
        if live_subs:
            lines.append("message:\n" + render([rec], cfg, header=f"[agent-sub {cfg.name} -> subscriber {live_subs[0].id}]"))
        else:
            spec = self.spec_for(cfg, [rec])
            ok = severity_rank(event.severity) >= severity_rank(cfg.spawn_min_severity)
            lines.append("no live subscriber: " + (
                "would start: " + self.spawner.describe_start(cfg.name, **spec) if ok
                else f"below spawn_min_severity {cfg.spawn_min_severity}: queued only"))
            lines.append("opening prompt:\n" + spec["prompt"])
        return Outcome(rec["id"], "dry-run", "\n".join(lines))

    @staticmethod
    def _live_text(sub: Subscription, hosts: List[Dict[str, Any]]) -> str:
        if sub.tmux:
            return "tmux pane (no liveness receipt)"
        try:
            OmpLive.resolve(sub.session, hosts, titles=False)
        except RuntimeError as exc:
            return f"not live ({exc})"
        return "live"


class _Dead(RuntimeError):
    """The subscribed session is not live."""


class _Unreachable(RuntimeError):
    """Nobody can tell who is live (tg-ctl missing or broken)."""


def build_router(*, dry_run: bool = False, runner: Callable[..., Any] = subprocess.run,
                 clock: Callable[[], float] = time.time, log: Callable[[str], None] = _stderr) -> Router:
    """A router over the default XDG files, real omp-live and real tmux (the CLI's wiring)."""
    from .registry import default_registry
    from .spawner import ALLOW_UNDER_TEST_ENV, under_pytest

    state = DeliveryState(paths.state_path(), log=log)

    def refusal() -> Optional[str]:
        why = under_pytest([paths.state_dir()])
        return why if why and os.environ.get(ALLOW_UNDER_TEST_ENV) != "1" else None

    live = OmpLive(runner=runner)
    spawner = AgentSpawner(state=state, runner=runner, live=live, clock=clock, log=log,
                           tmux_socket=lambda: "agent-sub", session_name=lambda s: f"agent-sub-{s}",
                           slot_dir=lambda s: paths.agents_dir() / s, refusal=refusal)
    return Router(queue=EventQueue(paths.queue_dir()), registry=default_registry(), state=state, topics=Topics(),
                  live=live, spawner=spawner, runner=runner, clock=clock, dry_run=dry_run, log=log)
