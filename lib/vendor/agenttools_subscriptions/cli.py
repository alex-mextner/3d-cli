"""``agent-sub`` — subscribe, unsubscribe, publish, list, status, ack, replay, drain, topic, enable/disable."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

from . import paths
from .eventqueue import OPEN_STATES
from .model import SEVERITIES, WARNING, Event
from .registry import make_subscription
from .router import Outcome, Router, build_router
from .state import iso
from .topics import TopicConfig, Topics

USAGE_ERROR = 2


def _csv(values: Optional[Sequence[str]]) -> tuple:
    return tuple(sorted({p.strip() for v in values or () for p in v.split(",") if p.strip()}))


def _emit(args: argparse.Namespace, payload: Dict[str, Any], text: str) -> None:
    print(json.dumps(payload, ensure_ascii=False) if getattr(args, "json", False) else text)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-sub", description="Route events to the agent subscribed to a topic; "
                                "start one when nobody is.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("subscribe", help="subscribe an omp session (or a tmux pane) to a topic")
    s.add_argument("--topic", required=True)
    target = s.add_mutually_exclusive_group(required=True)
    target.add_argument("--session", help="omp sessionId (prefix) or pid; never matched by title")
    target.add_argument("--tmux", help="tmux pane/session target (Claude/Codex sessions; no receipt, ack-based)")
    s.add_argument("--kinds", action="append", help="fnmatch globs on the event kind (comma separated, repeatable)")
    s.add_argument("--sources", action="append", help="fnmatch globs on the event source")
    s.add_argument("--min-severity", default="info", choices=SEVERITIES)
    s.add_argument("--note", default="")
    s.add_argument("--once", action="store_true", help="remove the subscription after its first delivery")
    s.add_argument("--json", action="store_true")

    u = sub.add_parser("unsubscribe", help="remove subscriptions")
    u.add_argument("--id")
    u.add_argument("--session")
    u.add_argument("--topic")
    u.add_argument("--all", action="store_true")

    pub = sub.add_parser("publish", help="publish an event to a topic")
    pub.add_argument("--topic", required=True)
    pub.add_argument("--kind", required=True)
    pub.add_argument("--severity", default=WARNING, choices=SEVERITIES)
    pub.add_argument("--source", default="")
    pub.add_argument("--key", default="", help="normalised signature for dedup (never a pid or a time)")
    pub.add_argument("--text", default="", help="event text; '-' reads stdin")
    pub.add_argument("--data", default="", help="JSON object")
    pub.add_argument("--frame", action="append", default=[], help="evidence file path (repeatable)")
    pub.add_argument("--no-wait", action="store_true", help="do not wait for a freshly started agent; `drain` starts it")
    pub.add_argument("--dry-run", action="store_true", help="show the routing decision; store, send and start nothing")
    pub.add_argument("--json", action="store_true")

    ls = sub.add_parser("list", help="subscriptions and events")
    ls.add_argument("--topic")
    ls.add_argument("--state", action="append", choices=("pending", "delivered", "acked", "held", "escalated"))
    ls.add_argument("--events", action="store_true", help="only events")
    ls.add_argument("--subscriptions", action="store_true", help="only subscriptions")
    ls.add_argument("--json", action="store_true")

    st = sub.add_parser("status", help="health: liveness, stale subscribers, queue, agents, counters")
    st.add_argument("--json", action="store_true")

    ack = sub.add_parser("ack", help="the agent handled an event")
    ack.add_argument("id")
    ack.add_argument("--note", default="")

    rp = sub.add_parser("replay", help="deliver an event again; every earlier attempt stays in its audit trail")
    rp.add_argument("id")
    rp.add_argument("--no-wait", action="store_true")

    sub.add_parser("drain", help="retry pending events, re-send unacked ones, escalate exhausted ones")

    t = sub.add_parser("topic", help="topic configuration")
    tsub = t.add_subparsers(dest="topic_cmd", required=True)
    ts = tsub.add_parser("set")
    ts.add_argument("name")
    ts.add_argument("--role-file", help="the auto agent's system prompt (markdown)")
    ts.add_argument("--instructions-file", help="the 'What to do' steps added to every message")
    ts.add_argument("--cwd")
    ts.add_argument("--spawn-min-severity", choices=SEVERITIES)
    ts.add_argument("--dedup-window-s", type=float)
    ts.add_argument("--escalate", nargs=argparse.REMAINDER,
                    help="argv of the human escalation, e.g. --escalate tg --tag problem (must be the LAST option: it takes the rest)")
    tsub.add_parser("list")
    tshow = tsub.add_parser("show")
    tshow.add_argument("name")

    sub.add_parser("disable", help="kill switch on: events are stored (held), nothing is delivered or started")
    sub.add_parser("enable", help="kill switch off")
    return p


def cmd_subscribe(args: argparse.Namespace, router: Router) -> int:
    try:
        entry = make_subscription(topic=args.topic, session=args.session or "", tmux=args.tmux or "",
                                  kinds=_csv(args.kinds), sources=_csv(args.sources),
                                  min_severity=args.min_severity, note=args.note, created=iso(time.time()),
                                  once=args.once)
    except ValueError as exc:
        print(f"agent-sub: {exc}", file=sys.stderr)
        return USAGE_ERROR
    saved, new = router.registry.put(entry)
    _emit(args, {"subscription": saved.to_dict(), "new": new},
          f"{'subscribed' if new else 'updated'} {saved.id}: {saved.target}; {saved.filters()}")
    return 0


def cmd_unsubscribe(args: argparse.Namespace, router: Router) -> int:
    if not (args.id or args.session or args.all):
        print("agent-sub: unsubscribe needs --id, --session or --all", file=sys.stderr)
        return USAGE_ERROR
    gone = router.registry.remove(lambda s: (args.all or s.id == args.id
                                             or bool(args.session and s.session.startswith(args.session)))
                                  and (not args.topic or s.topic == args.topic))
    for s in gone:
        print(f"unsubscribed {s.id}: {s.target}; {s.filters()}")
    if not gone:
        print("nothing matched")
    return 0


def _read_text(args: argparse.Namespace) -> str:
    return sys.stdin.read() if args.text == "-" else args.text


def cmd_publish(args: argparse.Namespace, router: Router) -> int:
    try:
        data = json.loads(args.data) if args.data else {}
    except ValueError as exc:
        print(f"agent-sub: --data is not JSON: {exc}", file=sys.stderr)
        return USAGE_ERROR
    if not isinstance(data, dict):
        print("agent-sub: --data must be a JSON object", file=sys.stderr)
        return USAGE_ERROR
    event = Event(topic=args.topic, kind=args.kind, severity=args.severity, source=args.source,
                  text=_read_text(args), data=data, key=args.key, frames=tuple(args.frame))
    out: Outcome = router.publish(event, wait=not args.no_wait)
    _emit(args, {"id": out.event_id, "status": out.status, "detail": out.detail},
          f"{out.event_id}: {out.status}" + (f" — {out.detail}" if out.detail else ""))
    return 0


def _live_map(router: Router) -> Dict[str, str]:
    subs = router.registry.load()
    hosts, err = router._hosts(subs)
    out: Dict[str, str] = {}
    for s in subs:
        out[s.id] = f"unknown ({err})" if hosts is None and s.session else router._live_text(s, hosts or [])
    return out


def _event_line(r: Dict[str, Any]) -> str:
    e = r["event"]
    first = (e.get("text") or "").strip().splitlines()
    return (f"event {r['id']}  {r['state']:<9} x{r.get('count', 1)}  {e['severity']:<8} {e['source']} "
            f"{e['kind']}: {first[0][:100] if first else ''}")


def _print_list(args: argparse.Namespace, subs: List[Any], events: List[Dict[str, Any]], live: Dict[str, str]) -> None:
    if not args.events:
        for s in subs:
            print(f"subscription {s.id}  {s.target}  {s.filters()}  [{live.get(s.id)}]{' auto' if s.auto else ''}")
    if not args.subscriptions:
        print("\n".join(_event_line(r) for r in events))


def cmd_list(args: argparse.Namespace, router: Router) -> int:
    events = router.queue.list(args.topic, args.state)
    subs = [s for s in router.registry.load() if not args.topic or s.topic == args.topic]
    live = _live_map(router)
    if args.json:
        print(json.dumps({"subscriptions": [{**s.to_dict(), "live": live.get(s.id)} for s in subs],
                          "events": events}, ensure_ascii=False))
    else:
        _print_list(args, subs, events, live)
    return 0


def _queue_counts(router: Router) -> Dict[str, Dict[str, int]]:
    counts: Dict[str, Dict[str, int]] = {}
    for r in router.queue.list():
        by_state = counts.setdefault(r["topic"], {})
        by_state[r["state"]] = by_state.get(r["state"], 0) + 1
    return counts


def _print_status(report: Dict[str, Any], counts: Dict[str, Dict[str, int]], live: Dict[str, str],
                  counters: Dict[str, Any]) -> None:
    print(f"stop switch: {'ON (events are held)' if report['kill_switch'] else 'off'}")
    for topic, c in sorted(counts.items()):
        print(f"queue {topic}: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())))
    for sid, text in live.items():
        print(f"subscriber {sid}: {text}")
    for scope, row in counters.items():
        print(f"counters {scope}: " + ", ".join(f"{k} {v}" for k, v in sorted(row.items())))
    print(f"open events: {sum(v for c in counts.values() for k, v in c.items() if k in OPEN_STATES)}")


def cmd_status(args: argparse.Namespace, router: Router) -> int:
    state = router.state.read()
    live, counts = _live_map(router), _queue_counts(router)
    report = {"kill_switch": paths.kill_switch_on(), "queue": counts, "subscribers": live,
              "agents": state["agents"], "counters": state["counters"], "pruned": state["pruned"]}
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        _print_status(report, counts, live, state["counters"])
    return 0


def cmd_ack(args: argparse.Namespace, router: Router) -> int:
    rec = router.ack(args.id, args.note)
    if rec is None:
        print(f"agent-sub: no event {args.id!r}", file=sys.stderr)
        return 1
    print(f"acked {rec['id']}")
    return 0


def cmd_replay(args: argparse.Namespace, router: Router) -> int:
    out = router.replay(args.id, wait=not args.no_wait)
    if out is None:
        print(f"agent-sub: no event {args.id!r}", file=sys.stderr)
        return 1
    print(f"{out.event_id}: {out.status}" + (f" — {out.detail}" if out.detail else ""))
    return 0


def _read_file(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def cmd_topic(args: argparse.Namespace, router: Router) -> int:
    topics: Topics = router.topics
    if args.topic_cmd == "list":
        print("\n".join(topics.names()))
        return 0
    if args.topic_cmd == "show":
        from .topics import dumps
        print(dumps(topics.get(args.name)))
        return 0
    cfg: TopicConfig = topics.get(args.name)
    updates = {"role": _read_file(args.role_file), "instructions": _read_file(args.instructions_file),
               "cwd": args.cwd, "spawn_min_severity": args.spawn_min_severity,
               "dedup_window_s": args.dedup_window_s, "escalate": args.escalate or None}
    for key, value in updates.items():
        if value is not None:
            setattr(cfg, key, value)
    try:
        topics.set(cfg)
    except ValueError as exc:
        print(f"agent-sub: {exc}", file=sys.stderr)
        return USAGE_ERROR
    print(f"topic {cfg.name} saved")
    return 0


def cmd_switch(args: argparse.Namespace, router: Router) -> int:
    path = paths.kill_switch_path()
    if args.cmd == "disable":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"disabled {iso(time.time())}\n", encoding="utf-8")
        print(f"kill switch ON ({path}): events are held, nothing is delivered or started")
    else:
        path.unlink(missing_ok=True)
        print("kill switch off")
    return 0


def cmd_drain(args: argparse.Namespace, router: Router) -> int:
    for line in router.drain():
        print(line)
    return 0


def main(argv: Optional[List[str]] = None, router: Optional[Router] = None) -> int:
    args = build_parser().parse_args(argv)
    dry = bool(getattr(args, "dry_run", False))
    router = router or build_router(dry_run=dry)
    handlers = {"subscribe": cmd_subscribe, "unsubscribe": cmd_unsubscribe, "publish": cmd_publish,
                "list": cmd_list, "status": cmd_status, "ack": cmd_ack, "replay": cmd_replay, "drain": cmd_drain,
                "topic": cmd_topic, "disable": cmd_switch, "enable": cmd_switch}
    return handlers[args.cmd](args, router)
