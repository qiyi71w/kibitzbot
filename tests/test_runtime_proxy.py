"""The run environment's egress proxy (infra image) as a process: reaching allowed targets
through an upstream proxy, the way the deployment host's allowlist proxy is chained."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

PROXY = Path(__file__).parents[1] / "src/kibitzbot/runtime/images/infra/proxy.py"


def _listen(handle: Callable[[socket.socket], None]) -> int:
    server = socket.create_server(("127.0.0.1", 0))

    def accept() -> None:
        while True:
            conn, _ = server.accept()
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return server.getsockname()[1]


def _echo(conn: socket.socket) -> None:
    with conn:
        while data := conn.recv(4096):
            conn.sendall(data)


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while data := src.recv(4096):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        dst.close()


def _read_head(conn: socket.socket) -> bytes:
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = conn.recv(1)
        if not chunk:
            break
        head += chunk
    return head


class Upstream:
    """A CONNECT proxy that records requests and only tunnels to ``allowed``."""

    def __init__(self, allowed: set[str]) -> None:
        self.allowed = allowed
        self.requests: list[str] = []
        self.port = _listen(self._handle)

    def _handle(self, conn: socket.socket) -> None:
        line = _read_head(conn).split(b"\r\n", 1)[0].decode()
        self.requests.append(line)
        target = line.split(" ")[1]
        if target not in self.allowed:
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            conn.close()
            return
        host, port = target.rsplit(":", 1)
        out = socket.create_connection((host, int(port)))
        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        threading.Thread(target=_pipe, args=(conn, out), daemon=True).start()
        _pipe(out, conn)


@pytest.fixture
def echo_port() -> int:
    return _listen(_echo)


def _start_proxy(allow: str, upstream: int) -> tuple[subprocess.Popen[str], int]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PROXY_ALLOW": allow,
        "PROXY_PORT": str(port),
        "PROXY_UPSTREAM": f"http://127.0.0.1:{upstream}",
    }
    proc = subprocess.Popen(
        [sys.executable, "-u", str(PROXY)], env=env, stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout is not None
    assert '"event": "start"' in proc.stdout.readline()
    return proc, port


@pytest.fixture
def proxy_for() -> Iterator[Callable[[str, int], int]]:
    procs: list[subprocess.Popen[str]] = []

    def start(allow: str, upstream: int) -> int:
        proc, port = _start_proxy(allow, upstream)
        procs.append(proc)
        return port

    yield start
    for proc in procs:
        proc.kill()
        proc.wait()


def _connect(proxy_port: int, target: str) -> tuple[socket.socket, str]:
    client = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    client.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    return client, _read_head(client).split(b"\r\n", 1)[0].decode()


def test_allowed_target_is_tunnelled_through_the_upstream_proxy(
    echo_port: int, proxy_for: Callable[[str, int], int]
) -> None:
    target = f"127.0.0.1:{echo_port}"
    upstream = Upstream({target})
    port = proxy_for(target, upstream.port)

    client, status = _connect(port, target)
    with client:
        assert status == "HTTP/1.1 200 Connection Established"
        client.sendall(b"ping")
        assert client.recv(4) == b"ping"
    assert upstream.requests == [f"CONNECT {target} HTTP/1.1"]


def test_target_the_upstream_refuses_fails_and_one_off_the_allowlist_never_reaches_it(
    echo_port: int, proxy_for: Callable[[str, int], int]
) -> None:
    target = f"127.0.0.1:{echo_port}"
    upstream = Upstream(set())
    port = proxy_for(target, upstream.port)

    refused, refused_status = _connect(port, target)
    refused.close()
    denied, denied_status = _connect(port, "example.com:443")
    denied.close()

    assert refused_status == "HTTP/1.1 502 Bad Gateway"
    assert denied_status == "HTTP/1.1 403 Forbidden"
    assert upstream.requests == [f"CONNECT {target} HTTP/1.1"]
