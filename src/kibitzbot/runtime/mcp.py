"""kibitzbot's MCP server for one run, served by the Orchestrator on a Unix socket.

The server speaks MCP Streamable HTTP with plain JSON responses (no SSE stream) and
serves only ``/mcp/<run_id>``; every request must carry the run's bearer token. A relay
container on the run's Harness network forwards TCP connections to the socket, so agy
reaches the server by name while the server, its tools and the authoritative execution
record stay on the Orchestrator side, out of reach of the commands it runs.

Every accepted ``initialize`` and every refused request is appended to the run's journal
(JSON lines). agy keeps running without the tools when the handshake fails, so
``McpServer.initialized`` (an ``initialize`` in the journal for this run id) is the
evidence that the tools were available.

Tools are ``McpTool`` values; the command tool lives in ``kibitzbot.runtime.execution``.
Further read-only tools (issue index queries) are added by passing more ``McpTool``s.

Every tool result is capped on its way out (``RESPONSE_CAP`` UTF-8 bytes): a longer text is
cut to its beginning and end, and ``structuredContent`` is left out when it does not fit
next to the text. agy 1.5.23 replaces a longer tool result with a preview and points the
agent at the full text in a file under agy's HOME (``brain/<conversation>/
.system_generated/steps/<n>/output.txt``); reading it there hits the deny rule on that
directory and voids the phase as a Soft denial. The cap only shortens what the agent sees:
tools keep their own complete records (the execution record keeps what it always kept),
and what the agent is shown is cut from the same text.
"""

from __future__ import annotations

import hmac
import json
import os
import socketserver
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

DEFAULT_PROTOCOL_VERSION = "2025-06-18"
_MAX_BODY = 1_000_000
RESPONSE_CAP = 4000
"""UTF-8 bytes of a tool result's text (plus ``structuredContent`` when present).

Observed with agy 1.5.23 on ASCII output: a result agy rendered as 6,615 bytes reached the
agent whole, results of 16,143 bytes were replaced by a 10,237-character preview. Whether
agy counts characters, bytes or tokens is not known; 4,000 bytes stays under the observed
limit even when every character takes three bytes or counts as a token of its own."""
MAX_SOCKET_PATH = 107
"""Bytes of a Unix socket path that fit its address (``sun_path`` holds 108 on Linux, with
the terminating NUL)."""


@dataclass(frozen=True, slots=True)
class ToolResult:
    text: str
    structured: Mapping[str, Any] | None = None
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class McpTool:
    name: str
    description: str
    input_schema: Mapping[str, Any]
    call: Callable[[Mapping[str, Any]], ToolResult]


class Journal:
    """Append-only JSON-lines log shared by the server's request threads."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def append(self, **record: Any) -> None:
        line = json.dumps({"t": round(time.time(), 3), **record}, ensure_ascii=False)
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text("utf-8").splitlines() if line]


class McpServer:
    def __init__(
        self,
        *,
        run_id: str,
        token: str,
        socket_path: Path,
        journal: Path,
        tools: Sequence[McpTool],
        response_cap: int = RESPONSE_CAP,
    ) -> None:
        if len(os.fsencode(socket_path)) > MAX_SOCKET_PATH:
            raise ValueError(
                f"MCP socket path is too long for a Unix socket address "
                f"({len(os.fsencode(socket_path))} > {MAX_SOCKET_PATH} bytes): {socket_path}"
            )
        self._response_cap = response_cap
        self.run_id = run_id
        self.endpoint_path = f"/mcp/{run_id}"
        self._expected_auth = f"Bearer {token}".encode()
        self._socket_path = socket_path
        self.journal = Journal(journal)
        self._tools = {tool.name: tool for tool in tools}
        self._server: _UnixHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(self._tools)

    def start(self) -> None:
        self._socket_path.unlink(missing_ok=True)
        server = _UnixHTTPServer(str(self._socket_path), _Handler)
        server.mcp = self
        # The relay container's user is not the Orchestrator's user.
        os.chmod(self._socket_path, 0o666)  # noqa: S103
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        self.journal.append(event="start", run_id=self.run_id, tools=list(self._tools))

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self._socket_path.unlink(missing_ok=True)

    def initialized(self) -> bool:
        """Whether a client completed ``initialize`` against this run's endpoint."""
        return any(
            r.get("event") == "initialize" and r.get("run_id") == self.run_id
            for r in self.journal.read()
        )

    def authorize(self, path: str, authorization: str) -> int:
        """HTTP status for a request: 0 when it may proceed."""
        if path.rstrip("/") != self.endpoint_path:
            return 404
        if not hmac.compare_digest(authorization.encode(), self._expected_auth):
            return 401
        return 0

    def dispatch(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        method, mid = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if method != "initialize":
            name = params.get("name") if method == "tools/call" else None
            self.journal.append(event="request", run_id=self.run_id, method=method, tool=name)
        if mid is None:  # notification
            return None
        if method == "initialize":
            version = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
            self.journal.append(
                event="initialize",
                run_id=self.run_id,
                protocol=version,
                client=params.get("clientInfo"),
            )
            result: dict[str, Any] = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "kibitz", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
                    for t in self._tools.values()
                ]
            }
        elif method == "tools/call":
            tool = self._tools.get(str(params.get("name")))
            if tool is None:
                return _error(mid, -32602, f"unknown tool {params.get('name')!r}")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, Mapping):
                return _error(mid, -32602, "arguments must be an object")
            outcome = tool.call(arguments)
            text = shorten(outcome.text, self._response_cap)
            result = {"content": [{"type": "text", "text": text}], "isError": outcome.is_error}
            if outcome.structured is not None and text == outcome.text:
                structured = dict(outcome.structured)
                size = len(text.encode()) + len(json.dumps(structured, ensure_ascii=False).encode())
                if size <= self._response_cap:
                    result["structuredContent"] = structured
        elif method == "ping":
            result = {}
        else:
            return _error(mid, -32601, f"method not found: {method}")
        return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def shorten(text: str, cap: int) -> str:
    """``text`` within ``cap`` UTF-8 bytes: its beginning and end around a marker.

    Both parts are cut on character boundaries, so every line shown is part of ``text``.
    """
    data = text.encode()
    if len(data) <= cap:
        return text
    marker_room = 120
    keep = max((cap - marker_room) // 2, 1)
    head = data[:keep].decode("utf-8", "ignore")
    tail = data[-keep:].decode("utf-8", "ignore")
    omitted = len(data) - len(head.encode()) - len(tail.encode())
    return (
        f"{head}\n[... {omitted} bytes not shown; rerun with a filter such as grep or tail "
        f"...]\n{tail}"
    )


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    mcp: McpServer


class _Handler(BaseHTTPRequestHandler):
    """HTTP/1.0: one request per connection, as in the configuration agy was verified with."""

    server: _UnixHTTPServer

    def address_string(self) -> str:  # Unix sockets have no peer address
        return "relay"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _reply(self, status: int, body: bytes = b"", extra: Mapping[str, str] = {}) -> None:
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self) -> bool:
        mcp = self.server.mcp
        status = mcp.authorize(self.path, self.headers.get("Authorization", ""))
        if status:
            mcp.journal.append(
                event="reject",
                run_id=mcp.run_id,
                status=status,
                method=self.command,
                path=self.path if self.path.startswith("/.well-known/") else None,
            )
            self._reply(status)
            return False
        return True

    def do_POST(self) -> None:
        if not self._authorized():
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > _MAX_BODY:
            self._reply(413)
            return
        try:
            body = json.loads(self.rfile.read(length) or b"null")
        except json.JSONDecodeError:
            self._reply(400)
            return
        messages = body if isinstance(body, list) else [body]
        if not all(isinstance(m, dict) for m in messages):
            self._reply(400)
            return
        replies = [r for r in map(self.server.mcp.dispatch, messages) if r is not None]
        if not replies:
            self._reply(202)
            return
        data = json.dumps(replies if isinstance(body, list) else replies[0]).encode()
        extra = {}
        if any(m.get("method") == "initialize" for m in messages):
            extra["Mcp-Session-Id"] = uuid.uuid4().hex
        self._reply(200, data, extra)

    def do_GET(self) -> None:
        # No server-initiated stream; OAuth discovery paths get 404 via _authorized.
        if self._authorized():
            self._reply(405)

    do_DELETE = do_GET
