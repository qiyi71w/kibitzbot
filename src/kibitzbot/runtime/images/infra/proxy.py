"""Egress proxy for one container network: HTTP CONNECT to allowlisted hosts only.

No TLS interception and no plain-HTTP forwarding. Each request is logged to stdout as one
JSON line with the target host, port and verdict; headers and bodies are never logged.

    PROXY_ALLOW=host1,host2:443   exact host (or host:port) match; anything else gets 403
    PROXY_UPSTREAM=http://h:p     optional: reach allowed targets through this HTTP proxy
                                  (CONNECT), for hosts where only that proxy may go out
"""

import asyncio
import json
import os
import sys
import time
from urllib.parse import urlsplit

ALLOW = {a.strip().lower() for a in os.environ.get("PROXY_ALLOW", "").split(",") if a.strip()}
PORT = int(os.environ.get("PROXY_PORT", "3128"))
_upstream = urlsplit(os.environ.get("PROXY_UPSTREAM", ""))
UPSTREAM = (_upstream.hostname, _upstream.port or 3128) if _upstream.hostname else None


def allowed(host, port):
    host = host.lower()
    return host in ALLOW or f"{host}:{port}" in ALLOW


def log(**record):
    sys.stdout.write(json.dumps({"t": round(time.time(), 3), **record}) + "\n")
    sys.stdout.flush()


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def refuse(writer, status):
    writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    await writer.drain()
    writer.close()


async def handle(reader, writer):
    try:
        line = (await reader.readline()).decode("latin-1").strip()
        while (await reader.readline()) not in (b"\r\n", b"\n", b""):
            pass
        method, target, _ = line.split(" ", 2)
    except (ValueError, ConnectionError):
        writer.close()
        return
    if method != "CONNECT":
        parts = urlsplit(target)
        log(method=method, host=parts.hostname or target, port=parts.port or 80, allowed=False)
        await refuse(writer, "403 Forbidden")
        return
    host, _, port_text = target.rpartition(":")
    try:
        port = int(port_text)
    except ValueError:
        await refuse(writer, "400 Bad Request")
        return
    if not allowed(host, port):
        log(method="CONNECT", host=host, port=port, allowed=False)
        await refuse(writer, "403 Forbidden")
        return
    try:
        up_reader, up_writer = await asyncio.wait_for(open_upstream(host, port), 20)
    except (OSError, TimeoutError) as exc:
        log(method="CONNECT", host=host, port=port, allowed=True, upstream_error=type(exc).__name__)
        await refuse(writer, "502 Bad Gateway")
        return
    log(method="CONNECT", host=host, port=port, allowed=True)
    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    await writer.drain()
    await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))


async def open_upstream(host, port):
    """A connection to ``host:port``: direct, or tunnelled through ``UPSTREAM``."""
    if UPSTREAM is None:
        return await asyncio.open_connection(host, port)
    reader, writer = await asyncio.open_connection(*UPSTREAM)
    writer.write(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
    await writer.drain()
    status = (await reader.readline()).decode("latin-1").split(" ", 2)
    while (await reader.readline()) not in (b"\r\n", b"\n", b""):
        pass
    if len(status) < 2 or status[1] != "200":
        writer.close()
        raise ConnectionRefusedError(f"upstream refused: {' '.join(status[1:]).strip()}")
    return reader, writer


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", PORT)  # noqa: S104
    log(event="start", allow=sorted(ALLOW))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
