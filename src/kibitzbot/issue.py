"""The issue a phase works on, as the Phase runner receives it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class IssueComment:
    id: int
    author: str
    author_association: str
    body: str
    created_at: datetime


class ChangeKind(StrEnum):
    COMMENT = "comment"
    COMMENT_EDITED = "comment_edited"
    BODY_EDITED = "body_edited"
    """The Reporter edited the issue body."""


@dataclass(frozen=True, slots=True)
class IssueChange:
    """One change a Follow-up batch reports: a new or edited comment, or a body edit."""

    kind: ChangeKind
    author: str
    author_association: str
    body: str
    """The comment's text, or the issue's new body, as of the change."""
    comment_id: int = 0
    """The comment's id; ``0`` for a body edit."""


@dataclass(frozen=True, slots=True)
class Reopened:
    """What a triage of an issue kibitzbot closed and that was reopened since knows about it."""

    duplicate_of: int
    """The issue kibitzbot took it for a duplicate of; 0 when unknown."""
    comment: int
    """The id of the Reporter's comment that queued kibitzbot's reopen; 0 when there is
    none (a Maintainer reopened the issue)."""


@dataclass(frozen=True, slots=True)
class Issue:
    """An issue thread: ``author`` is the Reporter; comments are in creation order.

    ``changes`` is set for a Follow-up only: what its batch brought since the last Verdict.
    ``reopened`` is set for a triage after kibitzbot's close was undone.
    """

    number: int
    title: str
    body: str
    author: str
    created_at: datetime
    comments: tuple[IssueComment, ...] = ()
    changes: tuple[IssueChange, ...] = ()
    reopened: Reopened | None = None
