"""The run's MCP server and its command tool, over the server's real Unix socket.

Commands run on the test host through ``local_runner`` instead of ``docker exec``; the
tool, its limits and the execution record are the same code.
"""

from __future__ import annotations

import http.client
import json
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kibitzbot.runtime.execution import (
    Captured,
    ExecLimits,
    exec_command_tool,
    local_runner,
    read_records,
)
from kibitzbot.runtime.mcp import McpServer

RUN_ID = "run1"
TOKEN = "per-run-token"  # noqa: S105 - synthetic


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: Path) -> None:
        super().__init__("localhost")
        self._path = str(path)

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self._path)


class Client:
    def __init__(self, socket_path: Path) -> None:
        self._socket = socket_path
        self._id = 0

    def post(
        self, body: Any, *, path: str = f"/mcp/{RUN_ID}", token: str = TOKEN
    ) -> tuple[int, Any]:
        conn = _UnixConnection(self._socket)
        conn.request(
            "POST",
            path,
            json.dumps(body),
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, json.loads(data) if data else None

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        status, reply = self.post(
            {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        )
        assert status == 200
        return reply

    def exec(self, **arguments: Any) -> dict[str, Any]:
        return self.call("tools/call", {"name": "exec_command", "arguments": arguments})["result"]


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[McpServer, Client, Path]]:
    work = tmp_path / "work"
    work.mkdir()
    (work / "sub").mkdir()
    record = tmp_path / "exec.jsonl"
    limits = ExecLimits(default_timeout=30, max_timeout=60, output_cap=1000)
    mcp = McpServer(
        run_id=RUN_ID,
        token=TOKEN,
        socket_path=tmp_path / "mcp.sock",
        journal=tmp_path / "mcp.jsonl",
        tools=[exec_command_tool(local_runner(work), record, limits)],
    )
    mcp.start()
    try:
        yield mcp, Client(tmp_path / "mcp.sock"), record
    finally:
        mcp.close()


def test_initialize_against_the_run_endpoint_marks_the_tools_available(server) -> None:
    mcp, client, _ = server
    assert not mcp.initialized()

    reply = client.call(
        "initialize", {"protocolVersion": "2025-11-25", "clientInfo": {"name": "t"}}
    )

    assert reply["result"]["protocolVersion"] == "2025-11-25"
    assert mcp.initialized()
    tools = client.call("tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["exec_command"]


@pytest.mark.parametrize(
    ("path", "token", "status"),
    [(f"/mcp/{RUN_ID}", "wrong", 401), ("/mcp/other-run", TOKEN, 404)],
)
def test_requests_for_another_run_are_refused(server, path: str, token: str, status: int) -> None:
    mcp, client, _ = server

    got, _ = client.post(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, path=path, token=token
    )

    assert got == status
    assert not mcp.initialized()


def test_every_command_is_recorded_with_its_outcome(server) -> None:
    _, client, record = server

    result = client.exec(command="echo out; echo err >&2; pwd; exit 3", cwd="sub")

    assert result["isError"] is False
    assert result["content"][0]["text"].startswith("exit_code: 3\n")
    [entry] = read_records(record)
    assert entry.command == "echo out; echo err >&2; pwd; exit 3"
    assert entry.cwd == "sub"
    assert entry.exit_code == 3
    assert entry.timed_out is False
    assert entry.stdout.splitlines()[0] == "out"
    assert entry.stdout.rstrip().endswith("/work/sub")
    assert entry.stderr == "err\n"
    assert entry.duration >= 0
    assert entry.started_at


def test_a_command_past_its_timeout_is_stopped_and_recorded_as_timed_out(server) -> None:
    _, client, record = server

    result = client.exec(command="echo started; sleep 30", timeout_seconds=1)

    assert result["content"][0]["text"].startswith("timed out after 1s")
    [entry] = read_records(record)
    assert entry.timed_out is True
    assert entry.exit_code is None
    assert entry.stdout == "started\n"
    assert entry.duration < 15


def test_output_beyond_the_cap_keeps_head_and_tail(server) -> None:
    _, client, record = server

    client.exec(
        command="printf 'HEAD\\n'; head -c 5000 /dev/zero | tr '\\0' x; printf '\\nTAIL\\n'"
    )

    [entry] = read_records(record)
    assert entry.stdout.startswith("HEAD\n")
    assert entry.stdout.endswith("\nTAIL\n")
    assert "bytes omitted ..." in entry.stdout
    assert len(entry.stdout.encode()) < 1100


def test_requested_timeout_is_limited_to_the_maximum(tmp_path: Path) -> None:
    seen: list[tuple[int, int]] = []

    def runner(command: str, cwd: str, timeout: int, cap: int) -> Captured:
        seen.append((timeout, cap))
        return Captured(0, False, "", "", 0.0)

    limits = ExecLimits(default_timeout=5, max_timeout=60, output_cap=10)
    tool = exec_command_tool(runner, tmp_path / "exec.jsonl", limits)
    tool.call({"command": "x", "timeout_seconds": 10_000})
    tool.call({"command": "x"})

    assert seen == [(60, 10), (5, 10)]


@pytest.mark.parametrize("cwd", ["..", "../outside", "/etc", "sub/../../x"])
def test_a_working_directory_outside_the_checkout_is_refused_without_running(
    server, cwd: str
) -> None:
    _, client, record = server

    result = client.exec(command="touch escaped", cwd=cwd)

    assert result["isError"] is True
    assert read_records(record) == []
