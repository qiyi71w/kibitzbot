"""Write operations and their Shadow mode form: Drafts in the private shadow repository.

A run plans its GitHub writes as ``WriteOp`` values. Every write currently goes to a Draft:
one Draft issue per target issue in the shadow repository, with each later run appended
as a comment. A write-stage gate and the pre-write secret scan sit in front of
``DraftPublisher.publish`` and decide which operations execute directly instead.

Draft text never creates a link, mention or cross-reference: the original issue is cited
as plain text inside a code span, and everything that came from the issue thread or a
Verdict is inside a fenced code block, where GitHub renders no references.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from kibitzbot.github import GitHubApp
from kibitzbot.phases import AuditStatus, Phase
from kibitzbot.profile import WriteStage

APPROVE_COMMAND = "可以"
WITHDRAW_COMMAND = "撤回"


class WriteKind(StrEnum):
    REACTION = "reaction"
    LABELS = "labels"
    COMMENT = "comment"
    CLOSE = "close"

    @property
    def required_stage(self) -> WriteStage:
        """Lowest write stage at which this operation is executed instead of drafted."""
        return _REQUIRED_STAGE[self]


_REQUIRED_STAGE = {
    WriteKind.REACTION: WriteStage.LABELS,
    WriteKind.LABELS: WriteStage.LABELS,
    WriteKind.COMMENT: WriteStage.COMMENTS,
    WriteKind.CLOSE: WriteStage.CLOSE_DUPLICATES,
}


@dataclass(frozen=True, slots=True)
class WriteOp:
    kind: WriteKind
    payload: dict[str, Any]
    """``reaction``: ``content``; ``labels``: ``labels``; ``close``: ``state_reason``;
    ``comment``: the report content the comment template renders (``kind`` plus fields)."""


@dataclass(frozen=True, slots=True)
class PhaseRecord:
    """A phase Verdict as shown in a Draft."""

    phase: Phase
    verdict: dict[str, Any]
    audit: AuditStatus | None


def draft_title(repo: str, number: int) -> str:
    return f"Draft: {repo} issue {number}"


def render_draft(
    repo: str,
    number: int,
    issue_title: str,
    run_label: str,
    outcome: str,
    phases: Sequence[PhaseRecord],
    writes: Sequence[WriteOp],
) -> str:
    lines = [
        f"**kibitzbot Draft** · {run_label}",
        "",
        f"Original issue: {code_span(f'{repo} issue {number}')}",
        "",
        "Original title:",
        "",
        fenced(issue_title, "text"),
        "",
        f"Workflow result: {code_span(outcome)}",
        "",
        "### Pending writes",
        "",
    ]
    for index, op in enumerate(writes, 1):
        stage = f"(stage {code_span(op.kind.required_stage)})"
        lines.append(f"{index}. {_describe(op)} {stage}")
        if op.kind is WriteKind.COMMENT:
            lines[-1] += ":"
            lines += ["", fenced(json.dumps(op.payload, ensure_ascii=False, indent=2), "json")]
    lines += ["", "### Verdicts", ""]
    for record in phases:
        audit = record.audit.value if record.audit else "not_applicable"
        lines += [
            f"#### {record.phase.value} (audit: {audit})",
            "",
            fenced(json.dumps(record.verdict, ensure_ascii=False, indent=2), "json"),
            "",
        ]
    lines.append(
        f"Review: reply {code_span(APPROVE_COMMAND)} to approve or "
        f"{code_span(WITHDRAW_COMMAND)} to withdraw."
    )
    return "\n".join(lines) + "\n"


def _describe(op: WriteOp) -> str:
    if op.kind is WriteKind.REACTION:
        return f"Add reaction {code_span(op.payload['content'])} to the issue"
    if op.kind is WriteKind.LABELS:
        return "Add labels " + ", ".join(code_span(label) for label in op.payload["labels"])
    if op.kind is WriteKind.CLOSE:
        return f"Close the issue as {code_span(op.payload['state_reason'])}"
    return f"Comment with the {code_span(op.payload['kind'])} report"


def fenced(text: str, info: str = "") -> str:
    """``text`` in a fenced code block that no backtick run inside it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{info}\n{text}\n{fence}"


def code_span(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    ticks = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def parse_review(body: str) -> bool | None:
    """``True`` for approve, ``False`` for withdraw, ``None`` for any other comment."""
    text = body.strip()
    if text == APPROVE_COMMAND:
        return True
    if text == WITHDRAW_COMMAND:
        return False
    return None


class DraftPublisher:
    """Posts Drafts to the shadow repository: the first run opens the Draft issue."""

    def __init__(self, github: GitHubApp, shadow_repo: str) -> None:
        self._github = github
        self.shadow_repo = shadow_repo

    def post(
        self, existing: tuple[str, int] | None, repo: str, number: int, body: str
    ) -> tuple[tuple[str, int], int | None]:
        """Returns the Draft issue and the new comment id (``None`` when it opened the issue)."""
        if existing is None:
            shadow_number = self._github.create_issue(
                self.shadow_repo, draft_title(repo, number), body
            )
            return (self.shadow_repo, shadow_number), None
        return existing, self._github.create_comment(existing[0], existing[1], body)
