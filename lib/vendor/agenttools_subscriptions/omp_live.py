"""The ``tg-ctl omp-live`` bridge into live omp sessions (status + send with receipt).

Lifted from 3d-cli (``printer_ops.watch_sinks.OmpLive``). Liveness is asked afresh before every
delivery and never cached; a send counts only with the host's ``accepted`` receipt for that request
id and session. The subprocess runner is injectable so tests never reach a real session.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from typing import Any, Callable, Dict, List

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class OmpLive:
    STATUS_TIMEOUT_S = 10.0   # `status` probes every socket itself: more than this means a stuck bridge
    SEND_TIMEOUT_S = 30.0

    def __init__(self, *, runner: Runner = subprocess.run, tgctl: str = "tg-ctl",
                 request_prefix: str = "agent-sub") -> None:
        self.runner = runner
        self.tgctl = tgctl
        self.request_prefix = request_prefix

    def sessions(self) -> List[Dict[str, Any]]:
        """The live omp sessions NOW: ``omp-live status`` drops a registry entry whose pid is gone
        and probes each live socket, within STATUS_TIMEOUT_S."""
        try:
            r = self.runner([self.tgctl, "omp-live", "status", "--json"], text=True, capture_output=True,
                            timeout=self.STATUS_TIMEOUT_S)
        except FileNotFoundError as exc:
            raise RuntimeError(f"{self.tgctl} not found: cannot reach omp sessions") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"tg-ctl omp-live status did not answer within {self.STATUS_TIMEOUT_S:g} s") from exc
        if r.returncode != 0:
            raise RuntimeError(f"tg-ctl omp-live status exit {r.returncode}: {(r.stderr or '').strip()[:200]}")
        try:
            hosts = json.loads(r.stdout or "[]")
        except ValueError as exc:
            raise RuntimeError(f"tg-ctl omp-live status printed no JSON: {(r.stdout or '').strip()[:120]!r}") from exc
        return [h for h in hosts if isinstance(h, dict)] if isinstance(hosts, list) else []

    @staticmethod
    def _matchers(t: str, titles: bool) -> List[Callable[[Dict[str, Any]], bool]]:
        matchers: List[Callable[[Dict[str, Any]], bool]] = [
            lambda h: str(h.get("pid")) == t,
            lambda h: str(h.get("sessionId", "")) == t,
            lambda h: str(h.get("sessionId", "")).startswith(t),
        ]
        if titles:
            matchers.append(lambda h: t.lower() in str(h.get("title") or "").lower())
        return matchers

    @staticmethod
    def _only(t: str, sel: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(sel) > 1:
            names = "; ".join(f"{h.get('pid')} {h.get('title')!r}" for h in sel)
            raise RuntimeError(f"steer target {t!r} matches {len(sel)} sessions ({names}); "
                               "use the sessionId (prefix) or pid")
        return sel

    @staticmethod
    def resolve(target: str, hosts: List[Dict[str, Any]], *, titles: bool = True) -> List[Dict[str, Any]]:
        """pid, sessionId, sessionId prefix, then (with ``titles``) a unique title substring; ``all`` =
        every host. Subscriptions pass titles=False: a dead session id that merely appears in another
        session's title must not reach that session."""
        if target == "all":
            return hosts
        for match in OmpLive._matchers(target, titles):
            sel = [h for h in hosts if match(h)]
            if sel:
                return OmpLive._only(target, sel)
        raise RuntimeError(f"no live omp session matches {target!r} (see: omp-steer list)")

    def send(self, host: Dict[str, Any], text: str) -> None:
        """Deliver ``text`` and require the host's receipt: ``ok`` + ``accepted`` for THIS request id
        and session. An exit 0 without it (an old bridge, a half answer) counts as NOT delivered."""
        rid = f"{self.request_prefix}-{int(time.time() * 1000)}-{host.get('pid')}-{uuid.uuid4().hex[:8]}"
        sid = str(host.get("sessionId"))
        try:
            r = self.runner([self.tgctl, "omp-live", "send", str(host.get("pid")), "--request-id", rid,
                             "--session", sid, text],
                            text=True, capture_output=True, timeout=self.SEND_TIMEOUT_S)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"omp-live send to {host.get('pid')}: no acknowledgement within "
                               f"{self.SEND_TIMEOUT_S:g} s") from exc
        out = (r.stdout or "").strip()
        if r.returncode != 0 or '"ok":false' in out.replace(" ", ""):
            raise RuntimeError(f"omp-live send to {host.get('pid')} failed: {(out or r.stderr or '').strip()[:300]}")
        if not self._acknowledged(out, rid, sid):
            raise RuntimeError(f"omp-live send to {host.get('pid')} was not acknowledged (no `accepted` receipt for "
                               f"request {rid}): {out[:200] or '(empty answer)'}")

    @staticmethod
    def _acknowledged(out: str, rid: str, sid: str) -> bool:
        for line in reversed(out.splitlines()):
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if isinstance(reply, dict):
                return (reply.get("ok") is True and reply.get("accepted") is True
                        and reply.get("requestId") == rid and str(reply.get("sessionId")) == sid)
        return False
