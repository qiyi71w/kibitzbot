"""The MCP command tool and its execution record.

``exec_command`` runs one shell command in the run's Exec container and appends
``{command, cwd, exit_code, timed_out, stdout, stderr, duration}`` to the run's execution
record. That record, written by the Orchestrator rather than inside the container, is the
authoritative evidence of what ran: reproduction audits compare Verdict claims against it.

Every command has a timeout (the agent may ask for less or more, within the configured
maximum) and stdout and stderr are each capped: beyond the cap the record keeps the head
and the tail with a marker giving the number of bytes left out.
"""

from __future__ import annotations

import posixpath
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, cast

from kibitzbot.runtime.mcp import RESPONSE_CAP, Journal, McpTool, ToolResult
from kibitzbot.runtime.settings import WORKDIR

EXEC_TOOL = "exec_command"

KILL_GRACE = 5
"""Seconds between the timeout's TERM and KILL inside the container."""


@dataclass(frozen=True, slots=True)
class ExecLimits:
    default_timeout: int = 300
    max_timeout: int = 1800
    output_cap: int = 16_000
    """Bytes kept per stream (stdout, stderr)."""


@dataclass(frozen=True, slots=True)
class Captured:
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    duration: float


@dataclass(frozen=True, slots=True)
class ExecRecord:
    command: str
    cwd: str
    """Directory relative to the checkout root (``.`` for the root)."""
    exit_code: int | None
    """``None`` when the command was stopped at its timeout."""
    timed_out: bool
    stdout: str
    stderr: str
    duration: float
    started_at: str


CommandRunner = Callable[[str, str, int, int], Captured]
"""``(command, cwd, timeout, output_cap) -> Captured``; ``cwd`` is relative to the checkout."""


def read_records(path: Path) -> list[ExecRecord]:
    """The execution record of a run (empty when no command ran)."""
    return [
        ExecRecord(**{k: v for k, v in r.items() if k in ExecRecord.__dataclass_fields__})
        for r in Journal(path).read()
    ]


def exec_command_tool(runner: CommandRunner, record: Path, limits: ExecLimits) -> McpTool:
    journal = Journal(record)

    def call(arguments: Mapping[str, Any]) -> ToolResult:
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return ToolResult("command must be a non-empty string", is_error=True)
        cwd = _checkout_relative(arguments.get("cwd"))
        if cwd is None:
            return ToolResult("cwd must be a directory inside the checkout", is_error=True)
        timeout = arguments.get("timeout_seconds", limits.default_timeout)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1:
            return ToolResult("timeout_seconds must be a positive integer", is_error=True)
        timeout = min(timeout, limits.max_timeout)
        started_at = datetime.now(UTC).isoformat(timespec="seconds")
        captured = runner(command, cwd, timeout, limits.output_cap)
        entry = ExecRecord(
            command=command,
            cwd=cwd,
            exit_code=captured.exit_code,
            timed_out=captured.timed_out,
            stdout=captured.stdout,
            stderr=captured.stderr,
            duration=round(captured.duration, 3),
            started_at=started_at,
        )
        journal.append(**asdict(entry))
        status = (
            f"timed out after {timeout}s" if entry.timed_out else f"exit_code: {entry.exit_code}"
        )
        text = f"{status}\n--- stdout ---\n{entry.stdout}\n--- stderr ---\n{entry.stderr}"
        return ToolResult(text, structured=asdict(entry), is_error=False)

    return McpTool(
        name=EXEC_TOOL,
        description=(
            "Run a shell command (bash -c) in the repository checkout inside the isolated "
            "execution container and return its exit code, stdout and stderr. This is the only "
            "way to run commands. The container has no network access except package "
            f"repositories. Output longer than {RESPONSE_CAP} bytes is shown cut to its "
            "beginning and end; rerun with a filter (grep, tail) to see other parts."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command line."},
                "cwd": {
                    "type": "string",
                    "description": "Working directory relative to the checkout root.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": limits.max_timeout,
                    "description": f"Default {limits.default_timeout}.",
                },
            },
            "required": ["command"],
        },
        call=call,
    )


def _checkout_relative(value: object) -> str | None:
    """``value`` as a path relative to the checkout root, ``None`` when it leaves it."""
    if value is None or value == "":
        return "."
    if not isinstance(value, str):
        return None
    if value == WORKDIR or value.startswith(WORKDIR + "/"):
        value = value[len(WORKDIR) :]
    elif value.startswith("/"):
        return None
    path = posixpath.normpath(value.lstrip("/") or ".")
    if path == ".." or path.startswith("../"):
        return None
    return path


def capture(
    argv: Sequence[str],
    *,
    cwd: Path | None,
    deadline: float,
    cap: int,
    env: Mapping[str, str] | None = None,
) -> Captured:
    """Run ``argv`` and keep at most ``cap`` bytes of each stream.

    ``deadline`` is a last-resort wall clock limit on the host side; the command's own
    timeout runs inside the container. Past it the process is killed and the result
    counts as timed out.
    """
    started = time.monotonic()
    proc = subprocess.Popen(  # noqa: S603
        list(argv),
        cwd=cwd,
        env=None if env is None else dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out, err = _Capped(cap), _Capped(cap)
    readers = [
        threading.Thread(target=out.drain, args=(cast(IO[bytes], proc.stdout),), daemon=True),
        threading.Thread(target=err.drain, args=(cast(IO[bytes], proc.stderr),), daemon=True),
    ]
    for reader in readers:
        reader.start()
    killed = False
    try:
        proc.wait(timeout=deadline)
    except subprocess.TimeoutExpired:
        killed = True
        proc.kill()
        proc.wait()
    for reader in readers:
        reader.join(timeout=10)
    return Captured(
        exit_code=None if killed else proc.returncode,
        timed_out=killed,
        stdout=out.text(),
        stderr=err.text(),
        duration=time.monotonic() - started,
    )


def timeout_argv(command: str, timeout: int) -> list[str]:
    """``bash -c command`` under coreutils ``timeout`` (exit 124/137 when it fires)."""
    return ["timeout", "-k", str(KILL_GRACE), str(timeout), "bash", "-c", command]


def mark_timeout(captured: Captured, timeout: int) -> Captured:
    """Interpret ``timeout``'s exit statuses as a timeout when the clock agrees."""
    if captured.exit_code in (124, 137) and captured.duration >= timeout:
        return Captured(None, True, captured.stdout, captured.stderr, captured.duration)
    return captured


def local_runner(root: Path) -> CommandRunner:
    """Runs commands directly in ``root``: for tests of the tool and its record only."""

    def run(command: str, cwd: str, timeout: int, cap: int) -> Captured:
        captured = capture(
            timeout_argv(command, timeout),
            cwd=root / cwd,
            deadline=timeout + KILL_GRACE + 10,
            cap=cap,
        )
        return mark_timeout(captured, timeout)

    return run


class _Capped:
    """Keeps the first and last ``cap // 2`` bytes of a stream and counts the rest."""

    def __init__(self, cap: int) -> None:
        self._half = max(cap // 2, 1)
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0

    def drain(self, stream: IO[bytes]) -> None:
        while chunk := stream.read(65536):
            self._total += len(chunk)
            room = self._half - len(self._head)
            if room > 0:
                self._head += chunk[:room]
                chunk = chunk[room:]
            if chunk:
                self._tail += chunk
                del self._tail[: max(len(self._tail) - self._half, 0)]

    def text(self) -> str:
        omitted = self._total - len(self._head) - len(self._tail)
        if omitted <= 0:
            return (bytes(self._head) + bytes(self._tail)).decode("utf-8", "replace")
        return (
            bytes(self._head).decode("utf-8", "replace")
            + f"\n[... {omitted} bytes omitted ...]\n"
            + bytes(self._tail).decode("utf-8", "replace")
        )
