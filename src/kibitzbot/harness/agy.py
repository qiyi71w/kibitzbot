"""Harness adapter for the unmodified ``agy`` CLI (ADR 0001).

Each phase is one ``agy -p --output-format stream-json --json-schema …`` process, resumed
with ``--conversation`` after the first phase. The caller prepares ``home`` as an empty
directory holding only what the run needs (credential file, the issue's conversation
files); the adapter never reads or prints the credential and passes agy an environment
without secrets.

Detection rules come from observed agy 1.5.23 behaviour on linux_amd64: exit status and
``status`` do not reveal Soft denials, so four independent signals are checked; login
failure is exit 1 plus a fixed text in agy's own diagnostics (stderr or the result's
``error``, never a tool's output), matched case-insensitively because agy capitalises it
differently depending on how it was started.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from kibitzbot.harness import (
    PhaseResult,
    SessionUsage,
    SoftDenial,
    SoftDenialBasis,
    TokenUsage,
)
from kibitzbot.phases import ErrorKind, Phase
from kibitzbot.verdict import outcome_problems, parse_verdict, validation_errors

DEFAULT_PRINT_TIMEOUTS: Mapping[Phase, float] = {
    Phase.CLASSIFICATION: 15 * 60,
    Phase.REPRODUCTION: 45 * 60,
    Phase.FOLLOW_UP: 45 * 60,
}
"""``--print-timeout`` per phase, in seconds."""

DEFAULT_SETTINGS: Mapping[str, Any] = {}
"""Minimal settings for isolated diagnosis only.

This is not a configuration for untrusted repositories: the deny/allow rules and MCP
servers for production runs are supplied by the caller.
"""

_DEFAULT_AGENT_MODE = ""
"""``agentMode`` value that pins agy's default (approval-requiring) mode instead of auto."""

AGENT_ENV_PATH = "/usr/local/bin:/usr/bin:/bin"

_AUTH_REQUIRED = re.compile("authentication required", re.IGNORECASE)
_USAGE_SIGN_IN = re.compile("please sign in to view account usage", re.IGNORECASE)
_STDERR_AUTO_DENIED = "auto-denied"
_LOG_SOFT_DENY = re.compile(
    r'soft-denying tool confirmation(?: "(?P<tool>[^"]*)")?(?: at step (?P<step>\d+))?'
)
_PERMISSION_ERROR_TEXTS = ("permission check failed", "denied permission")
_COMMAND_TOOL = re.compile(r"^(?:run_command|mcp_.+_exec_command)$")
"""Tools whose DONE state without output means the command never ran: the built-in
command tool and every MCP server's ``exec_command``."""
WEB_SEARCH_TOOL = "search_web"


@dataclass(frozen=True, slots=True)
class QuotaBucket:
    id: str
    remaining_fraction: float
    reset_time: datetime


@dataclass(frozen=True, slots=True)
class QuotaReading:
    """``agy usage --json``; ``buckets`` is empty when ``error_kind`` is set."""

    buckets: tuple[QuotaBucket, ...]
    error_kind: ErrorKind | None


def read_log(path: Path) -> bytes:
    """An agy log file, or ``b""`` when it is missing or not a regular file. The directory
    is the Harness container's (``/out``): a link there is not followed and a FIFO does not
    block, so the container cannot make the host read anything else."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return b""
    with os.fdopen(fd, "rb") as f:
        return f.read() if stat.S_ISREG(os.fstat(fd).st_mode) else b""


@dataclass(slots=True)
class _Process:
    exit_code: int | None
    stdout: str
    stderr: str
    duration: float
    timed_out: bool


@dataclass(slots=True)
class _Stream:
    result: Mapping[str, Any] | None = None
    first_conversation_id: str | None = None
    tool_steps: dict[int, Mapping[str, Any]] = field(default_factory=dict)
    subagent_steps: dict[int, Mapping[str, Any]] = field(default_factory=dict)


class AgyHarness:
    """Runs phases through ``agy``.

    ``agy_command`` is the executable plus any fixed leading arguments; ``home`` becomes
    ``$HOME`` of every agy process; each run writes its own ``--log-file`` under
    ``log_dir``. agy logs contain the account e-mail: keep them out of public artifacts.

    ``agent`` selects a custom main agent (``--agent``) whose definition the caller put
    in the HOME. ``web_search`` says whether this run's tool set includes ``search_web``;
    when it does not, a ``search_web`` step voids the phase. A subagent step always does.
    """

    def __init__(
        self,
        *,
        home: Path,
        log_dir: Path,
        agy_command: Sequence[str] = ("agy",),
        settings: Mapping[str, Any] = DEFAULT_SETTINGS,
        print_timeouts: Mapping[Phase, float] = DEFAULT_PRINT_TIMEOUTS,
        kill_grace: float = 60.0,
        agent: str | None = None,
        web_search: bool = False,
    ) -> None:
        executable = shutil.which(agy_command[0]) if agy_command else None
        if executable is None:
            raise FileNotFoundError(f"agy executable not found: {agy_command[:1]}")
        self._command = (executable, *agy_command[1:])
        self._home = home
        self._log_dir = log_dir
        self._settings = {**settings, "agentMode": _DEFAULT_AGENT_MODE}
        self._print_timeouts = dict(print_timeouts)
        self._kill_grace = kill_grace
        self._agent = agent
        self._web_search = web_search

    def run_phase(
        self,
        workspace: Path,
        phase: Phase,
        prompt: str,
        schema: Mapping[str, Any],
        conversation_id: str | None,
        model: str | None,
        prev_cumulative: SessionUsage | None,
    ) -> PhaseResult:
        print_timeout = self._print_timeouts[phase]
        self._log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        log_file = self._log_dir / f"{stamp}-{phase}-{uuid.uuid4().hex[:8]}.log"
        args = [
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--json-schema",
            json.dumps(schema),
            "--settings",
            json.dumps(self._settings),
            "--print-timeout",
            f"{print_timeout:g}s",
            "--log-file",
            str(log_file),
        ]
        if conversation_id is not None:
            args += ["--conversation", conversation_id]
        if model is not None:
            args += ["--model", model]
        if self._agent is not None:
            args += ["--agent", self._agent]
        proc = self._spawn(args, cwd=workspace, timeout=print_timeout + self._kill_grace)
        log_text = read_log(log_file).decode(errors="replace")
        return _interpret(
            proc,
            log_text,
            phase,
            schema,
            conversation_id,
            prev_cumulative,
            print_timeout,
            web_search=self._web_search,
        )

    def read_quota(self) -> QuotaReading:
        """Remaining quota per pool via ``agy usage --json`` (spends no quota)."""
        proc = self._spawn(["usage", "--json"], cwd=self._home, timeout=120)
        if proc.timed_out:
            return QuotaReading((), ErrorKind.TIMEOUT)
        if proc.exit_code == 1 and _USAGE_SIGN_IN.search(proc.stdout + proc.stderr):
            return QuotaReading((), ErrorKind.AUTH_FAILED)
        if proc.exit_code != 0:
            return QuotaReading((), ErrorKind.HARNESS_ERROR)
        try:
            groups = json.loads(proc.stdout)["command"]["data"]["groups"]
            buckets = tuple(
                QuotaBucket(
                    id=b["id"],
                    remaining_fraction=float(b["remaining_fraction"]),
                    reset_time=datetime.fromisoformat(b["reset_time"]),
                )
                for g in groups
                for b in g["buckets"]
            )
        except (ValueError, KeyError, TypeError):
            return QuotaReading((), ErrorKind.HARNESS_ERROR)
        return QuotaReading(buckets, None)

    def _spawn(self, args: list[str], *, cwd: Path, timeout: float) -> _Process:
        env = {"PATH": AGENT_ENV_PATH, "HOME": str(self._home), "LANG": "C.UTF-8", "TERM": "dumb"}
        started = time.monotonic()
        proc = subprocess.Popen(
            [*self._command, *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc.pid)
            stdout, stderr = proc.communicate()
        finally:
            # agy starts helper processes; none may outlive the phase.
            _kill_group(proc.pid)
        return _Process(
            exit_code=None if timed_out else proc.returncode,
            stdout=stdout,
            stderr=stderr,
            duration=time.monotonic() - started,
            timed_out=timed_out,
        )


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def _parse_stream(stdout: str) -> _Stream:
    stream = _Stream()
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("event")
        if kind == "init":
            stream.first_conversation_id = stream.first_conversation_id or event.get(
                "conversation_id"
            )
        elif kind == "result":
            stream.result = event.get("result")
        elif kind == "step_update":
            step = event.get("step_update") or {}
            index = step.get("step_index")
            if not isinstance(index, int):
                continue
            if step.get("step_type") == "tool":
                stream.tool_steps[index] = step
            elif step.get("step_type") == "subagent":
                stream.subagent_steps[index] = step
        elif kind is None and "status" in event and "conversation_id" in event:
            # Failures before the session starts print the plain result envelope.
            stream.result = event
    return stream


def tool_steps(stdout: str) -> list[Mapping[str, Any]]:
    """The final state of every tool step in an agy stream-json output, in step order."""
    steps = _parse_stream(stdout).tool_steps
    return [steps[index] for index in sorted(steps)]


def _soft_denials(
    stream: _Stream, stderr: str, log_text: str, *, web_search: bool
) -> tuple[SoftDenial, ...]:
    found: list[SoftDenial] = []
    if _STDERR_AUTO_DENIED in stderr:
        found.append(SoftDenial(SoftDenialBasis.STDERR_AUTO_DENIED))
    for match in _LOG_SOFT_DENY.finditer(log_text):
        step = match.group("step")
        found.append(
            SoftDenial(
                SoftDenialBasis.LOG_SOFT_DENY,
                tool_name=match.group("tool"),
                step_index=int(step) if step is not None else None,
            )
        )
    for index in sorted(stream.tool_steps):
        step = stream.tool_steps[index]
        tool = step.get("tool_name")
        info = step.get("tool_info") or {}
        message = str((info.get("error") or {}).get("message", ""))
        if step.get("state") == "ERROR" and any(t in message for t in _PERMISSION_ERROR_TEXTS):
            found.append(SoftDenial(SoftDenialBasis.TOOL_PERMISSION_ERROR, tool, index))
        elif (
            step.get("state") == "DONE"
            and _COMMAND_TOOL.match(str(tool or ""))
            and not info.get("output")
        ):
            found.append(SoftDenial(SoftDenialBasis.COMMAND_WITHOUT_OUTPUT, tool, index))
        if tool == WEB_SEARCH_TOOL and not web_search:
            found.append(SoftDenial(SoftDenialBasis.WEB_SEARCH_NOT_ALLOWED, tool, index))
    for index in sorted(stream.subagent_steps):
        found.append(SoftDenial(SoftDenialBasis.SUBAGENT_STEP, None, index))
    return tuple(found)


def _session_usage(result: Mapping[str, Any]) -> SessionUsage:
    usage = result.get("usage") or {}
    return SessionUsage(
        usage=TokenUsage(**{k: int(usage.get(k, 0)) for k in TokenUsage.__dataclass_fields__}),
        duration_seconds=float(result.get("duration_seconds", 0.0)),
        num_turns=int(result.get("num_turns", 0)),
    )


def _diagnostics(stderr: str, result: Mapping[str, Any] | None) -> str:
    """What agy itself reports: its stderr and the result envelope's ``error``. Tool steps
    on stdout carry repository output (a build or a fetch can print anything) and are left
    out."""
    error = (result or {}).get("error")
    return stderr + "\n" + (error if isinstance(error, str) else "")


def _interpret(
    proc: _Process,
    log_text: str,
    phase: Phase,
    schema: Mapping[str, Any],
    conversation_id: str | None,
    prev_cumulative: SessionUsage | None,
    print_timeout: float,
    *,
    web_search: bool,
) -> PhaseResult:
    stream = _parse_stream(proc.stdout)
    result = stream.result
    returned_id = (result or {}).get("conversation_id") or stream.first_conversation_id
    cumulative = _session_usage(result) if result is not None and returned_id else None
    soft_denials = _soft_denials(stream, proc.stderr, log_text, web_search=web_search)

    def done(error_kind: ErrorKind | None, verdict: Any = None) -> PhaseResult:
        return PhaseResult(
            verdict=verdict,
            conversation_id=returned_id or conversation_id,
            usage_delta=cumulative.since(prev_cumulative) if cumulative else None,
            cumulative=cumulative,
            duration=proc.duration,
            soft_denials=soft_denials,
            error_kind=error_kind,
        )

    succeeded = proc.exit_code == 0 and result is not None and result.get("status") == "SUCCESS"
    if proc.exit_code == 1 and _AUTH_REQUIRED.search(_diagnostics(proc.stderr, result)):
        return done(ErrorKind.AUTH_FAILED)
    if proc.timed_out or (not succeeded and proc.duration >= print_timeout):
        return done(ErrorKind.TIMEOUT)
    if soft_denials:
        return done(ErrorKind.SOFT_DENIED)
    if not succeeded:
        return done(ErrorKind.HARNESS_ERROR)
    output = result.get("structured_output") if result is not None else None
    if (
        not isinstance(output, dict)
        or validation_errors(schema, output)
        or outcome_problems(phase, output)
    ):
        return done(ErrorKind.SCHEMA_INVALID)
    try:
        verdict = parse_verdict(phase, output)
    except (KeyError, TypeError, ValueError):
        return done(ErrorKind.SCHEMA_INVALID)
    return done(None, verdict)
