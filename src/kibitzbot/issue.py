"""The issue a phase works on, as the Phase runner receives it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class IssueComment:
    id: int
    author: str
    author_association: str
    body: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Issue:
    """An issue thread: ``author`` is the Reporter; comments are in creation order."""

    number: int
    title: str
    body: str
    author: str
    created_at: datetime
    comments: tuple[IssueComment, ...] = ()
