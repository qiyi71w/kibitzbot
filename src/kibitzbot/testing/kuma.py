"""Heartbeat receiver: a local HTTP stand-in for an Uptime Kuma push monitor.

``serve_kuma()`` answers ``GET /api/push/<token>`` on a random 127.0.0.1 port like Kuma
does and records each push's query parameters (``status``, ``msg``, ``ping``)::

    with serve_kuma() as kuma:
        push = KumaPush(kuma.url)
        ...
    assert kuma.pushes[-1]["status"] == "down"
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

PUSH_ID = "SyntheticPush42"
"""Token of the fake monitor; tests check it never leaks into logs or messages."""


@dataclass
class KumaReceiver:
    url: str
    pushes: list[dict[str, str]] = field(default_factory=list)
    status_code: int = 200
    """Status the receiver answers with; set to e.g. 500 to make pushes fail."""


@contextmanager
def serve_kuma() -> Iterator[KumaReceiver]:
    receiver = KumaReceiver(url="")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            if parts.path != f"/api/push/{PUSH_ID}":
                self.send_error(404)
                return
            receiver.pushes.append(dict(parse_qsl(parts.query, keep_blank_values=True)))
            body = json.dumps({"ok": receiver.status_code == 200}).encode()
            self.send_response(receiver.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    receiver.url = f"http://127.0.0.1:{server.server_port}/api/push/{PUSH_ID}?status=up&msg=OK"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield receiver
    finally:
        server.shutdown()
        server.server_close()
