"""Static evidence audit of a Classification that cannot be reproduced on Linux.

When the profile has no executable platform and the Classification asks for a
reproduction, the issue is reported as ``platform_unavailable`` on the strength of the
Verdict's static analysis alone. The audit checks that this analysis rests on code the
agent actually looked at in this run, before the worktree is removed:

1. ``static_findings`` is not empty and ``code_refs`` has at least one entry;
2. every code ref names a file that exists in the run's worktree;
3. every such file was read in this phase, by a successful ``read_file`` step of the
   Harness or by a command in the MCP execution record that names it.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kibitzbot.phases import AuditStatus
from kibitzbot.runtime.execution import ExecRecord
from kibitzbot.runtime.settings import WORKDIR
from kibitzbot.verdict import ClassificationVerdict

_REF_PATH = re.compile(r"^[^\s:#()]+")


@dataclass(frozen=True, slots=True)
class AuditResult:
    status: AuditStatus
    problems: tuple[str, ...] = ()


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


def _named_by(record: ExecRecord, path: str) -> bool:
    """Whether the command names ``path`` as a whole word (not a longer path or name)."""
    names = {path, f"{WORKDIR}/{path}"}
    if record.cwd not in (".", ""):
        names.add(posixpath.relpath(path, record.cwd))
    return any(
        re.search(rf"(?<![\w./-]){re.escape(n)}(?![\w/-]|\.\w)", record.command) for n in names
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
        if path not in read and not any(_named_by(r, path) for r in records):
            problems.append(f"code ref {ref!r} was not read in this phase")
    return AuditResult(AuditStatus.FAILED if problems else AuditStatus.PASSED, tuple(problems))
