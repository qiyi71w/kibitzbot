#!/usr/bin/env python3
"""allowlist egress proxy for the kibitz-run user.

Runs on the host as the dedicated `kibitz-proxy` user, listening on 127.0.0.1 only. The uid
egress filter lets `kibitz-run` (its rootless dockerd and every container behind slirp4netns)
open TCP connections to this port and nothing else, so every outbound byte of the run
environment passes through here.

- `CONNECT host:443` is tunnelled (no TLS interception) when `host` is on the allowlist.
- Plain-HTTP `GET`/`HEAD` with an absolute URI is forwarded for allowlisted hosts on port 80
  (apt mirrors).
- Every resolved upstream address must be globally routable (`ipaddress.is_global`); the proxy
  then connects to that vetted address itself, so DNS answers pointing at IMDS, RFC 1918,
  CGNAT or loopback are refused.
- One JSON line per request goes to stdout (journald): method, host, port, verdict. Headers
  and bodies are not logged.

Allowlist file (one entry per line, `#` comments): `host` exact match, or `*.suffix` for any
subdomain of suffix.
"""

import asyncio
import ipaddress
import json
import os
import socket
import sys
import time
from urllib.parse import urlsplit

LISTEN = os.environ.get("PROXY_LISTEN", "127.0.0.1:3128")
ALLOW_FILE = os.environ.get("PROXY_ALLOW_FILE", "/etc/kibitz/egress-allow.txt")
CONNECT_PORTS = {443}
HTTP_PORTS = {80}


def load_allow():
    exact, suffixes = set(), []
    with open(ALLOW_FILE) as f:
        for line in f:
            entry = line.split("#", 1)[0].strip().lower()
            if not entry:
                continue
            if entry.startswith("*."):
                suffixes.append(entry[1:])
            else:
                exact.add(entry)
    return exact, tuple(suffixes)


def allowed(host):
    exact, suffixes = load_allow()
    host = host.lower().rstrip(".")
    return host in exact or (bool(suffixes) and host.endswith(suffixes))


def log(**rec):
    print(json.dumps({"t": round(time.time(), 3), **rec}), flush=True)


async def resolve_global(host, port):
    try:
        ip = ipaddress.ip_address(host)
        addrs = [ip]
    except ValueError:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addrs = [ipaddress.ip_address(i[4][0]) for i in infos]
    if not addrs or not all(a.is_global for a in addrs):
        raise PermissionError(",".join(sorted({str(a) for a in addrs})))
    v4 = [a for a in addrs if a.version == 4]
    return str((v4 or addrs)[0])


async def deny(cw, code, reason):
    cw.write(f"HTTP/1.1 {code} {reason}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    try:
        await cw.drain()
    finally:
        cw.close()


async def pipe(r, w):
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        w.close()


async def read_head(cr):
    line = (await cr.readline()).decode("latin-1").rstrip("\r\n")
    headers = []
    while (h := await cr.readline()) not in (b"\r\n", b"\n", b""):
        headers.append(h)
    method, target, version = line.split(" ", 2)
    return method, target, version, headers


async def handle(cr, cw):
    try:
        method, target, version, headers = await asyncio.wait_for(read_head(cr), 15)
    except (ValueError, ConnectionError, TimeoutError, asyncio.IncompleteReadError):
        cw.close()
        return
    if method == "CONNECT":
        host, _, port = target.rpartition(":")
        host = host.strip("[]")
        port = int(port) if port.isdigit() else 0
        ok_port = port in CONNECT_PORTS
    elif method in ("GET", "HEAD") and target.startswith("http://"):
        u = urlsplit(target)
        host, port = u.hostname or "", u.port or 80
        ok_port = port in HTTP_PORTS
    else:
        log(method=method, target=target[:200], allowed=False, reason="method")
        await deny(cw, 405, "Method Not Allowed")
        return
    if not (ok_port and host and allowed(host)):
        log(method=method, host=host, port=port, allowed=False, reason="allowlist")
        await deny(cw, 403, "Forbidden")
        return
    try:
        addr = await resolve_global(host, port)
        ur, uw = await asyncio.wait_for(asyncio.open_connection(addr, port), 20)
    except PermissionError as e:
        log(method=method, host=host, port=port, allowed=False, reason="non-global", addrs=str(e))
        await deny(cw, 403, "Forbidden")
        return
    except (OSError, TimeoutError) as e:
        log(method=method, host=host, port=port, allowed=True, upstream_error=type(e).__name__)
        await deny(cw, 502, "Bad Gateway")
        return
    log(method=method, host=host, port=port, addr=addr, allowed=True)
    if method == "CONNECT":
        cw.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await cw.drain()
    else:
        u = urlsplit(target)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        hop = (b"proxy-", b"connection:", b"keep-alive:")
        keep = [h for h in headers if not h.lower().startswith(hop)]
        head = f"{method} {path} {version}\r\n".encode("latin-1")
        uw.write(head + b"".join(keep) + b"Connection: close\r\n\r\n")
        await uw.drain()
    await asyncio.gather(pipe(cr, uw), pipe(ur, cw))


async def main():
    host, _, port = LISTEN.rpartition(":")
    load_allow()
    server = await asyncio.start_server(handle, host, int(port))
    log(event="start", listen=LISTEN, allow_file=ALLOW_FILE)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
