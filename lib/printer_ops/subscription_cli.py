"""Printer subscription commands; registry and delivery state remain in subscriptions."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from errors import InvalidArgument, ThreeDError, UsageError
from printer_ops import subscriptions as _s
from printer_ops.subscription_help import _FLAGS, _LISTS, _VALUE
from printer_ops.watch import WARNING, Event


def _parse_value(argv: list[str], i: int, opts: dict[str, Any]) -> None:
    option = argv[i]
    if i + 1 >= len(argv):
        raise UsageError(f'{option} needs a value', command='printer')
    value = argv[i + 1]
    if option in _LISTS:
        opts.setdefault(option, []).extend(x.strip() for x in value.split(',') if x.strip())
    else:
        opts[option] = value


def parse(argv: list[str], allowed: set[str], sub: str) -> tuple[list[str], dict[str, Any]]:
    pos: list[str] = []
    opts: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _VALUE and a in allowed:
            _parse_value(argv, i, opts)
            i += 2
            continue
        if a in _FLAGS and a in allowed:
            opts[a] = True
        elif a.startswith('--'):
            raise UsageError(f'unknown option {a} for `printer {sub}`', command='printer', remediation=[f'See `3d printer {sub.split()[0]} --help`.'])
        else:
            pos.append(a)
        i += 1
    return (pos, opts)


def liveness(subs: list[_s.Subscription], live: _s.OmpLive) -> dict[str, dict[str, Any]]:
    """id -> {live: True/False/None, detail, pid?, sessionId?, title?} (None = cannot tell)."""
    out: dict[str, dict[str, Any]] = {}
    hosts: list[dict[str, Any]] | None = None
    err = ''
    if subs:
        try:
            hosts = live.sessions()
        except Exception as exc:
            err = str(exc)
    for s in subs:
        if hosts is None:
            out[s.id] = {'live': None, 'detail': f'unknown: {err}'}
            continue
        try:
            h = _s.OmpLive.resolve(s.session, hosts, titles=False)[0]
        except RuntimeError as exc:
            out[s.id] = {'live': False, 'detail': str(exc)}
        else:
            out[s.id] = {'live': True, 'pid': h.get('pid'), 'sessionId': h.get('sessionId'), 'title': h.get('title'), 'detail': f"pid {h.get('pid')} {str(h.get('title') or '')!r}"}
    return out


def _live_text(info: dict[str, Any]) -> str:
    if info['live'] is True:
        return 'live: yes — ' + info['detail']
    if info['live'] is False:
        return 'live: NO — ' + info['detail'] + ' (counts as unsubscribed: the printer agent gets its alerts)'
    return 'live: ' + info['detail']


def _check_printers(printers: tuple[str, ...]) -> None:
    from printer_ops.devices import load_devices
    known = load_devices()
    unknown = [n for n in printers if known and n not in known]
    if unknown:
        raise InvalidArgument('--printer', ','.join(unknown), sorted(known), command='printer', extra='Printers come from printer-devices.yaml (`3d printer list`).')


def _check_bed_free(printer: str) -> None:
    """`--on bed-free` needs the camera bed check of that printer (watch.bed.enabled)."""
    from printer_ops.bed import bed_config
    from printer_ops.devices import get_device
    if not bed_config(get_device(printer)).enabled:
        raise InvalidArgument('--on', 'bed-free', [f'a printer with watch.bed.enabled: true ({printer}: off)'], command='printer', extra='`3d printer bed --help` explains the camera bed check.')


def cmd_subscribe(argv: list[str]) -> int:
    _, opts = _s.parse(argv, {'--session', '--printer', '--kinds', '--min-severity', '--note', '--json', '--on', '--once'}, 'subscribe')
    if '--session' not in opts:
        raise UsageError('`printer subscribe` needs --session ID (the omp session that gets the alerts)', command='printer', remediation=['3d printer subscribe --session 01a12cd6 --printer u1', 'omp-steer list   # the live sessions'])
    sub = _s.make(session=opts['--session'], printers=opts.get('--printer'), kinds=opts.get('--kinds'), min_severity=opts.get('--min-severity', WARNING), note=opts.get('--note', ''), created=_s.iso(time.time()), on=opts.get('--on'), once=bool(opts.get('--once')))
    _s._check_printers(sub.printers)
    if sub.on == 'bed-free':
        _s._check_bed_free(sub.printers[0])
    live = _s.OmpLive()
    info = _s.liveness([sub], live)[sub.id]
    if info['live'] is True and info.get('sessionId') and (info['sessionId'] != sub.session):
        sub = _s.make(session=info['sessionId'], printers=list(sub.printers), kinds=list(sub.kinds), min_severity=sub.min_severity, note=sub.note, created=sub.created, on=sub.on, once=sub.once)
    reg = _s.Registry()
    entry, new = reg.put(sub)
    handed: list[str] = []
    if info['live'] is True:
        from printer_ops.printer_agent import PrinterAgents
        agents = PrinterAgents(live=live)
        host = {'pid': info['pid'], 'sessionId': info['sessionId'], 'title': info['title']}
        handed = [p for p in agents.known(entry.printers) if entry.takes_over(p) and agents.request_handoff(p, host)]
    if opts.get('--json'):
        print(json.dumps({**entry.to_dict(), 'new': new, 'live': info, 'handoff_requested': handed, 'registry': str(reg.path)}, ensure_ascii=False, indent=1))
        return 0
    print(f"{('subscribed' if new else 'updated')} {entry.id}: {entry.target} — {entry.filters()}")
    if entry.note:
        print(f'  note: {entry.note}')
    print(f'  {_s._live_text(info)}')
    for p in handed:
        print(f'  asked the temporary {p} agent to hand over to this session')
    print(f'  registry: {reg.path}')
    return 0


def cmd_unsubscribe(argv: list[str]) -> int:
    _, opts = _s.parse(argv, {'--session', '--id', '--all'}, 'unsubscribe')
    chosen = [k for k in ('--session', '--id', '--all') if k in opts]
    if len(chosen) != 1:
        raise UsageError('`printer unsubscribe` needs exactly one of --session ID, --id SUBID, --all', command='printer', remediation=['3d printer subscriptions   # shows the ids'])
    if '--session' in opts:
        target = _s._session(opts['--session'], '--session')

        def pick(s: _s.Subscription) -> bool:
            return s.session.startswith(target) or target.startswith(s.session)
    elif '--id' in opts:

        def pick(s: _s.Subscription) -> bool:
            return s.id == opts['--id']
    else:

        def pick(s: _s.Subscription) -> bool:
            return True
    reg = _s.Registry()
    gone = reg.remove(pick)
    for s in gone:
        print(f'removed {s.id}: {s.target} — {s.filters()}')
    if not gone:
        print(f"nothing to remove ({' '.join(f'{k} {opts[k]}' if k != '--all' else k for k in chosen)}); registry: {reg.path}")
    return 0


def _unwatched_printers(health: list[_s.Health]) -> list[str]:
    """Printers with a watcher (camera or `watch:` settings) and no live subscriber at warning level.
    Empty when liveness is unknown (tg-ctl missing: nothing can be said) or the devices cannot be read."""
    from printer_ops.devices import load_devices
    if health and all(h.live is None for h in health):
        return []
    try:
        devices = load_devices()
    except ThreeDError as exc:
        _s._log(f'cannot read the printer devices to look for unwatched printers: {exc.message}')
        return []
    return _s.unwatched([n for n, d in sorted(devices.items()) if d.access != 'offline' and _s.has_watcher(d)], health)


def _stale_text(h: _s.Health) -> str:
    last = h.last_success or 'never'
    return f"STALE: {' and '.join(h.reasons)} — {h.failed} failed in total, last success {last}; remove it: 3d printer unsubscribe --id {h.sub.id}"


def _print_subscription(s: _s.Subscription, reg: _s.Registry, live: dict[str, dict[str, Any]],
                        state: dict[str, Any], by_id: dict[str, _s.Health], now: float) -> None:
    st = state.get(s.id, {})
    print(f'{s.id}  {s.target} — {s.filters()}')
    print(f'  {_s._live_text(live[s.id])}')
    last = f"{st['last_ts']} {st.get('last_printer')} {','.join(st.get('last_kinds') or [])} ({st.get('delivered', 0)} delivered)" if st.get('last_ts') else 'never'
    print(f'  last delivery: {last}')
    if st.get('last_error'):
        print(f"  last error: {st.get('last_error_ts')} {st['last_error']}")
    if (age := _s.dead_age_s(st, now)) is not None:
        days = reg.prune_after_days()
        print(f"  STALE: dead since {st.get('dead_since')} ({age / 3600:.1f} h); " + (f'removed automatically after {days:g} d' if days > 0 else 'automatic removal is off'))
    elif by_id[s.id].stale:
        print(f'  {_s._stale_text(by_id[s.id])}')
    if s.note:
        print(f'  note: {s.note}')


def cmd_list(argv: list[str]) -> int:
    _, opts = _s.parse(argv, {'--json'}, 'subscriptions')
    reg = _s.Registry()
    subs = reg.load()
    live = _s.liveness(subs, _s.OmpLive())
    full = _s.DeliveryState().read()
    state = full['subscriptions']
    now = time.time()
    health = _s.healths(subs, live, state)
    by_id = {h.sub.id: h for h in health}
    missing = _s._unwatched_printers(health)
    warnings = [f'warning: {p} has a watcher but no live subscriber at warning level: its alerts go to the temporary printer agent or nowhere. Subscribe a live session: 3d printer subscribe --session ID --printer {p}' for p in missing]
    if opts.get('--json'):
        print(json.dumps([{**s.to_dict(), 'live': live[s.id], 'state': state.get(s.id, {}), 'dead_for_s': _s.dead_age_s(state.get(s.id), now), 'stale': by_id[s.id].stale, 'stale_reasons': by_id[s.id].reasons, 'consecutive_failed': by_id[s.id].consecutive_failed, 'last_success': by_id[s.id].last_success} for s in subs], ensure_ascii=False, indent=1))
        for w in warnings:
            print(w, file=sys.stderr)
        return 0
    if not subs:
        print(f'no subscriptions (registry: {reg.path})\nAdd one: 3d printer subscribe --session ID --printer NAME')
    for s in subs:
        _print_subscription(s, reg, live, state, by_id, now)
    if subs:
        print(f'registry: {reg.path}')
    for p in full['pruned'][-5:]:
        print(f"pruned {p.get('pruned')}: {p.get('id')} (session {p.get('session')}, dead since {p.get('dead_since')})")
    for line in _s.counter_lines(full['counters']):
        print(f'delivery failures {line}')
    for w in warnings:
        print(w)
    return 0


def cmd_test(argv: list[str]) -> int:
    pos, opts = _s.parse(argv, {'--kind', '--severity', '--text', '--frame', '--send'}, 'subscriptions test')
    if len(pos) != 1:
        raise UsageError('`printer subscriptions test` takes one PRINTER', command='printer', remediation=['3d printer subscriptions test u1 --frame /tmp/u1.jpg'])
    printer = _s.names(pos[0], 'PRINTER')[0]
    kind = opts.get('--kind', 'vision_spaghetti')
    severity = _s._severity(opts.get('--severity', WARNING), '--severity')
    text = opts.get('--text') or f'{printer}: [TEST] synthetic {kind} alert from `3d printer subscriptions test` — not a real event; check the routing, do not message the user'
    data: dict[str, Any] = {'test': True}
    if opts.get('--frame'):
        frame = Path(opts['--frame']).expanduser()
        if not frame.is_file():
            from errors import InputNotFound
            raise InputNotFound(str(frame), command='printer')
        data['frame'] = str(frame.resolve())
    event = Event(printer, kind, severity, text, data, key=f'{printer}:{kind}:test:{time.time()}')
    sink = _s.SubscriptionSink(dry_run=not opts.get('--send'))
    matching = [s for s in sink.entries() if s.matches(event)]
    if not matching:
        print(f'no subscription matches {printer} {kind} ({severity}); the {printer} printer agent would get it. See: 3d printer subscriptions')
        return 1
    d = _s.Dispatcher(dedup_s=0)
    d.add(printer, [sink])
    got = d.process([event])
    mode = 'delivered' if opts.get('--send') else 'dry run (--send delivers)'
    print(f"{mode}: {printer} {kind} ({severity}) matches {', '.join(s.id for s in matching)}; a live subscriber took it: {('yes' if got else f'no (the {printer} printer agent would get it)')}")
    return 0 if got else 1
