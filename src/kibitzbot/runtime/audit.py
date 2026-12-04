"""Evidence audits of a phase's Verdict against what actually happened in the run.

**Static evidence audit** of a Classification that cannot be reproduced on Linux. When the
profile has no executable platform and the Classification asks for a reproduction, the
issue is reported as ``platform_unavailable`` on the strength of the Verdict's static
analysis alone. The audit checks that this analysis rests on code the agent actually
looked at in this run, before the worktree is removed:

1. ``static_findings`` is not empty and ``code_refs`` has at least one entry;
2. every code ref names a file that exists in the run's worktree;
3. every such file was read in this phase: by a successful ``read_file`` step of the
   Harness, or by a command in the MCP execution record that names it in a part of the
   command (pipeline or list element) that shows file content. Commands that only list
   files or report on them (``LISTING_COMMANDS``, e.g. ``ls`` or ``stat``) name a file
   without reading it.

**Reproduction audit**, in two steps:

1. ``execution_audit``: every command the Verdict claims, whatever its outcome, is in the
   MCP execution record with the claimed exit code, and every non-empty line of its
   ``output_excerpt`` occurs in that record's output. A ``reproduced`` claim also needs at
   least one claimed command and at least one excerpt line: an exit code alone cannot tell
   an environment error from the reported failure (both are often exit 1).
2. ``rerun_audit`` (Replay, ``reproduced`` only): the same commands, re-run in a clean
   checkout with the agent's workspace changes, give the same exit codes and excerpt
   lines.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kibitzbot.phases import AuditStatus
from kibitzbot.runtime.execution import Captured, ExecRecord
from kibitzbot.runtime.settings import WORKDIR
from kibitzbot.verdict import (
    ClassificationVerdict,
    ReproductionCommand,
    ReproductionOutcome,
    ReproductionVerdict,
)

_REF_PATH = re.compile(r"^[^\s:#()]+")


@dataclass(frozen=True, slots=True)
class Claim:
    """A command the Verdict says it ran, located in the execution record."""

    command: str
    cwd: str
    """Directory it ran in, from the execution record."""
    exit_code: int
    output_excerpt: str


@dataclass(frozen=True, slots=True)
class AuditResult:
    status: AuditStatus
    problems: tuple[str, ...] = ()
    rerun: tuple[Claim, ...] = ()
    """Commands a Replay run must re-run in a clean checkout before the audit passes
    (the audit's second step); empty when there is no second step."""


def ref_path(ref: str) -> str | None:
    """The repository-relative file a code ref names (``path[:line][#symbol]``)."""
    match = _REF_PATH.match(ref.strip().strip("`"))
    if not match:
        return None
    path = match.group(0)
    if path == WORKDIR or path.startswith(WORKDIR + "/"):
        path = path[len(WORKDIR) :]
    path = posixpath.normpath(path.lstrip("/"))
    if path in (".", "..") or path.startswith("../"):
        return None
    return path


def files_read(steps: Iterable[Mapping[str, Any]]) -> set[str]:
    """Repository-relative paths of the Harness's successful ``read_file`` steps."""
    paths: set[str] = set()
    for step in steps:
        if step.get("tool_name") != "read_file" or step.get("state") != "DONE":
            continue
        parameters = (step.get("tool_info") or {}).get("parameters") or {}
        value = parameters.get("Path") or parameters.get("path")
        if isinstance(value, str) and (value == WORKDIR or value.startswith(WORKDIR + "/")):
            paths.add(posixpath.normpath(value[len(WORKDIR) :].lstrip("/") or "."))
    return paths


LISTING_COMMANDS = frozenset(
    {
        *("ls", "dir", "tree", "find", "stat", "file", "du", "wc"),
        *("test", "[", "[[", "realpath", "readlink", "dirname", "basename"),
        *("md5sum", "sha1sum", "sha256sum", "sha512sum", "cksum", "echo", "printf", "touch"),
    }
)
"""Commands that list files or report on them (names, type, size, counts, checksums)
without showing their content: naming a file in one of them is no evidence of reading it.
Every other command naming a file (``cat``, ``sed -n``, ``head``, ``grep``, ``git show``,
…) counts as reading it. ``find -exec`` is counted with ``find``, as a listing."""
GIT_LISTING_COMMANDS = frozenset({"ls-files", "ls-tree", "status"})
"""``git`` subcommands that only list files."""

_SEPARATORS = frozenset({";", "&&", "||", "|", "|&", "&", "(", ")"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
_WRAPPERS = frozenset({"sudo", "env", "command", "time", "nice", "nohup", "exec"})


def _segments(command: str) -> list[list[str]]:
    """The simple commands of a shell command line, as word lists: split at newlines,
    ``;``, ``&&``, ``||``, ``|``, ``&`` and parentheses."""
    segments: list[list[str]] = []
    for line in command.splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:  # unbalanced quotes: fall back to plain words
            words = line.split()
        current: list[str] = []
        for word in words:
            if word in _SEPARATORS:
                segments.append(current)
                current = []
            else:
                current.append(word)
        segments.append(current)
    return [s for s in segments if s]


def _lists_only(words: Sequence[str]) -> bool:
    """Whether a simple command is one of the listing commands."""
    rest = list(words)
    while rest and (_ASSIGNMENT.match(rest[0]) or rest[0] in _WRAPPERS):
        rest.pop(0)
    if not rest:
        return True
    name = posixpath.basename(rest[0])
    if name == "git":
        args = iter(rest[1:])
        for arg in args:
            if arg in ("-C", "-c"):
                next(args, None)
            elif not arg.startswith("-"):
                return arg in GIT_LISTING_COMMANDS
        return True
    return name in LISTING_COMMANDS


def _read_by(record: ExecRecord, path: str) -> bool:
    """Whether a part of the command that can show file content names ``path`` as a whole
    word (not a longer path or name)."""
    names = {path, f"{WORKDIR}/{path}"}
    if record.cwd not in (".", ""):
        names.add(posixpath.relpath(path, record.cwd))
    patterns = [re.compile(rf"(?<![\w./-]){re.escape(n)}(?![\w/-]|\.\w)") for n in names]
    return any(
        any(p.search(" ".join(words)) for p in patterns)
        for words in _segments(record.command)
        if not _lists_only(words)
    )


def static_evidence_audit(
    verdict: ClassificationVerdict,
    worktree: Path,
    steps: Sequence[Mapping[str, Any]],
    records: Sequence[ExecRecord],
) -> AuditResult:
    problems: list[str] = []
    if not verdict.static_findings.strip():
        problems.append("static_findings is empty")
    if not verdict.code_refs:
        problems.append("code_refs is empty")
    read = files_read(steps)
    root = worktree.resolve()
    for ref in verdict.code_refs:
        path = ref_path(ref)
        target = (root / path).resolve() if path else None
        if target is None or not target.is_relative_to(root) or not target.is_file():
            problems.append(f"code ref {ref!r} names no file in the worktree")
            continue
        if path not in read and not any(_read_by(r, path) for r in records):
            problems.append(f"code ref {ref!r} was not read in this phase")
    return AuditResult(AuditStatus.FAILED if problems else AuditStatus.PASSED, tuple(problems))


def excerpt_lines(excerpt: str) -> list[str]:
    """The non-empty lines of an output excerpt, without surrounding whitespace."""
    return [line.strip() for line in excerpt.splitlines() if line.strip()]


def missing_lines(excerpt: str, stdout: str, stderr: str) -> list[str]:
    """Excerpt lines that occur in neither stream."""
    return [line for line in excerpt_lines(excerpt) if line not in stdout and line not in stderr]


def execution_audit(verdict: ReproductionVerdict, records: Sequence[ExecRecord]) -> AuditResult:
    """First step: the claimed commands against the run's MCP execution record.

    Every claimed command is checked, whatever the outcome; ``platform_unavailable`` and
    ``needs_info`` without commands rest on none and are not audited. A passing
    ``reproduced`` audit lists the claims for the Replay re-run.
    """
    reproduced = verdict.outcome is ReproductionOutcome.REPRODUCED
    if not verdict.commands and verdict.outcome in (
        ReproductionOutcome.PLATFORM_UNAVAILABLE,
        ReproductionOutcome.NEEDS_INFO,
    ):
        return AuditResult(AuditStatus.NOT_APPLICABLE)
    problems: list[str] = []
    if reproduced and not verdict.commands:
        problems.append("no command supports the reproduction")
    elif reproduced and not any(excerpt_lines(c.output_excerpt) for c in verdict.commands):
        problems.append("no output excerpt supports the reproduction")
    claims: list[Claim] = []
    for index, claimed in enumerate(verdict.commands, start=1):
        same = [r for r in records if r.command.strip() == claimed.command.strip()]
        if not same:
            problems.append(f"command {index} is not in the execution record: {claimed.command!r}")
            continue
        match = next(
            (
                r
                for r in same
                if r.exit_code == claimed.exit_code
                and not missing_lines(claimed.output_excerpt, r.stdout, r.stderr)
            ),
            None,
        )
        if match is None:
            problems.append(f"command {index}: {_mismatch(claimed, same)}")
            continue
        claims.append(Claim(match.command, match.cwd, claimed.exit_code, claimed.output_excerpt))
    if problems:
        return AuditResult(AuditStatus.FAILED, tuple(problems))
    return AuditResult(AuditStatus.PASSED, rerun=tuple(claims) if reproduced else ())


def rerun_audit(claims: Sequence[Claim], results: Sequence[Captured]) -> AuditResult:
    """Second step: the claims against their re-runs, in the same order."""
    problems: list[str] = []
    for index, (claim, result) in enumerate(zip(claims, results, strict=True), start=1):
        if result.timed_out:
            problems.append(f"re-run of command {index} timed out")
        elif result.exit_code != claim.exit_code:
            problems.append(
                f"re-run of command {index} exited {result.exit_code}, claimed {claim.exit_code}"
            )
        else:
            missing = missing_lines(claim.output_excerpt, result.stdout, result.stderr)
            if missing:
                problems.append(f"re-run of command {index} lacks excerpt line {missing[0]!r}")
    return AuditResult(AuditStatus.FAILED if problems else AuditStatus.PASSED, tuple(problems))


def _mismatch(claimed: ReproductionCommand, records: Sequence[ExecRecord]) -> str:
    """Why none of the records with the claimed command confirms the claim."""
    same_exit = [r for r in records if r.exit_code == claimed.exit_code]
    if not same_exit:
        seen = ", ".join(str(r.exit_code) for r in records)
        return f"exit code {claimed.exit_code} claimed, the record has {seen}"
    record = same_exit[-1]
    missing = missing_lines(claimed.output_excerpt, record.stdout, record.stderr)
    return f"excerpt line {missing[0]!r} is not in its output"
