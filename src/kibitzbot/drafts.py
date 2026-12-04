"""Write operations and their Shadow mode form: Drafts in the private shadow repository.

A run plans its GitHub writes as ``WriteOp`` values. ``kibitzbot.writes.WritePublisher``
runs them through the write-stage gate and the pre-write secret scan: operations above the
project's effective write stage are not executed but drafted. Drafts go to one Draft
issue per target issue in the shadow repository, with each later run appended as a
comment.

Draft text never creates a link, mention or cross-reference: the original issue is cited
as plain text inside a code span, and everything that came from the issue thread or a
Verdict, including the rendered comment, is inside a fenced code block, where GitHub
renders no references.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from kibitzbot.github import GitHubApp, read_pages
from kibitzbot.phases import AuditStatus, Phase
from kibitzbot.profile import WriteStage

APPROVE_COMMAND = "可以"
WITHDRAW_COMMAND = "撤回"


class WriteKind(StrEnum):
    REACTION = "reaction"
    LABELS = "labels"
    UNLABEL = "unlabel"
    """Remove labels kibitzbot added earlier (a changed Classification)."""
    COMMENT = "comment"
    CLOSE = "close"

    @property
    def required_stage(self) -> WriteStage:
        """Lowest write stage at which this operation is executed instead of drafted."""
        return _REQUIRED_STAGE[self]


_REQUIRED_STAGE = {
    WriteKind.REACTION: WriteStage.LABELS,
    WriteKind.LABELS: WriteStage.LABELS,
    WriteKind.UNLABEL: WriteStage.LABELS,
    WriteKind.COMMENT: WriteStage.COMMENTS,
    WriteKind.CLOSE: WriteStage.CLOSE_DUPLICATES,
}


@dataclass(frozen=True, slots=True)
class WriteOp:
    kind: WriteKind
    payload: dict[str, Any]
    """``reaction``: ``content``; ``labels`` and ``unlabel``: ``labels``; ``close``:
    ``state_reason``; ``comment``: ``kind`` (the report kind) and ``body`` (the rendered
    comment)."""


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
    *,
    stage: WriteStage = WriteStage.SHADOW,
    executed: Sequence[WriteOp] = (),
    refused: Sequence[tuple[WriteOp, str]] = (),
) -> str:
    """A Draft post: ``writes`` are the drafted operations; ``executed`` were carried out
    directly at ``stage``; ``refused`` were blocked for the given reason."""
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
        f"Effective write stage: {code_span(stage)}",
        "",
        "### Pending writes",
        "",
    ]
    for index, op in enumerate(writes, 1):
        stage_note = f"(stage {code_span(op.kind.required_stage)})"
        lines.append(f"{index}. {_describe(op)} {stage_note}")
        if op.kind is WriteKind.COMMENT:
            lines[-1] += ":"
            lines += ["", fenced(op.payload["body"].rstrip("\n"), "markdown")]
    if executed:
        lines += ["", "### Executed writes", ""]
        lines += [f"- {_describe(op)}" for op in executed]
    if refused:
        lines += ["", "### Refused writes", ""]
        lines += [f"- {_describe(op)}: {reason}" for op, reason in refused]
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
    if op.kind is WriteKind.UNLABEL:
        return "Remove labels " + ", ".join(code_span(label) for label in op.payload["labels"])
    if op.kind is WriteKind.CLOSE:
        return f"Close the issue as {code_span(op.payload['state_reason'])}"
    return f"Comment with the {code_span(op.payload['kind'])} report"


def fenced(text: str, info: str = "") -> str:
    """``text`` in a fenced code block that no backtick run inside it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{info}\n{text}\n{fence}"


def code_span(text: str) -> str:
    """``text`` as inline code on one line: runs of whitespace, line breaks included,
    become one space, so no blank line ends the span and no backtick run closes it."""
    text = " ".join(text.split())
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


@dataclass(frozen=True, slots=True)
class DraftPost:
    """A post in a Draft issue, as GitHub has it."""

    shadow: tuple[str, int]
    """The Draft issue: shadow repository and issue number."""
    comment_id: int | None
    """``None`` for the opening post (the Draft issue's body)."""
    created_at: datetime
    """GitHub's time of the post, which operator reviews are compared with."""


class DraftPublisher:
    """Posts Drafts to the shadow repository: the first run opens the Draft issue."""

    def __init__(self, github: GitHubApp, shadow_repo: str) -> None:
        self._github = github
        self.shadow_repo = shadow_repo

    def post(
        self, existing: tuple[str, int] | None, repo: str, number: int, body: str
    ) -> DraftPost:
        """Post ``body`` as a comment on ``existing``, or open the Draft issue with it."""
        if existing is None:
            shadow_number, created_at = self._github.create_issue(
                self.shadow_repo, draft_title(repo, number), body
            )
            return DraftPost((self.shadow_repo, shadow_number), None, created_at)
        comment_id, created_at = self._github.create_comment(existing[0], existing[1], body)
        return DraftPost(existing, comment_id, created_at)

    def find(self, repo: str, number: int) -> DraftPost | None:
        """The opening post of the issue's Draft issue as the shadow repository has it,
        found by its title; the oldest one if there are several. For recovery when the
        Draft issue may have been opened without kibitzbot recording it."""
        title = draft_title(repo, number)
        found = [
            (int(issue["number"]), issue["created_at"])
            for issue in read_pages(self._github, self.shadow_repo, "/issues", {"state": "all"})
            if issue["title"] == title and "pull_request" not in issue
        ]
        if not found:
            return None
        shadow_number, created_at = min(found)
        return DraftPost(
            (self.shadow_repo, shadow_number), None, datetime.fromisoformat(created_at)
        )
