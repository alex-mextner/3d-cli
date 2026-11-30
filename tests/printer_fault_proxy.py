"""A loopback proxy in front of a FakeMoonraker that answers an HTTP error for chosen paths and forwards the rest.

WHY: tests need the wire-level faults "the printer refuses the pause" and "its job history cannot be read" while the
rest of the printer (status, history list) is the shared fake. The proxy records EVERY request it sees, faulted or
not, in `requests` (method, path, query string), so a test can assert what a monitor sent to the printer."""

from __future__ import annotations

import http.client
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


@dataclass
class FaultProxy:
    upstream_port: int
    faults: dict[str, int] = field(
        default_factory=dict
    )  # path -> the HTTP status answered instead of the fake
    requests: list[tuple[str, str, str]] = field(
        default_factory=list
    )  # (method, path, query)
    port: int = 0

    def writes(self) -> list[str]:
        """The paths of every POST that reached (or was refused by) the printer."""
        return [path for method, path, _ in self.requests if method == "POST"]

    def handler(self) -> type[BaseHTTPRequestHandler]:
        proxy = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None:
                pass

            def _serve(self) -> None:
                parts = urlsplit(self.path)
                proxy.requests.append((self.command, parts.path, parts.query))
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                code = proxy.faults.get(parts.path)
                if code:
                    status, data = (
                        code,
                        b'{"error": {"message": "fault injected by the test"}}',
                    )
                else:
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", proxy.upstream_port, timeout=10
                    )
                    try:
                        conn.request(self.command, self.path, body=body or None)
                        reply = conn.getresponse()
                        status, data = reply.status, reply.read()
                    finally:
                        conn.close()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _serve

        return H

    @contextmanager
    def serve(self) -> Iterator[FaultProxy]:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        srv.daemon_threads = True
        self.port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            srv.shutdown()
            srv.server_close()
