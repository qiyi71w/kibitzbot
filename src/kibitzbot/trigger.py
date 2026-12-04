"""Trigger policy: a pure function deciding what an issue event leads to.

``decide`` sees only its ``TriggerInput``: the event, the issue's workflow state, the
actors' author associations, the rate counters and the profile. It performs no I/O; the
caller gathers the inputs, applies the ``Decision`` and records rate-limited triggers.

Rules implemented here cover new issues, the Maintainer @-mention on a skipped issue and
the reopen of an issue kibitzbot closed. Comment and edit rules (merge window, per-issue
daily limit, multi-author batches) and the Quota reserve gate extend this same function
with further inputs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from kibitzbot.profile import ProjectProfile
from kibitzbot.workflow_state import IssueState

MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
"""Author associations of a Maintainer (collaborator or above)."""

AUTHOR_RATE_LIMIT = 3
AUTHOR_RATE_WINDOW = timedelta(hours=1)


def is_maintainer(association: str) -> bool:
    return association.upper() in MAINTAINER_ASSOCIATIONS


class EventKind(StrEnum):
    ISSUE_OPENED = "issue_opened"
    ISSUE_REOPENED = "issue_reopened"
    ISSUE_CLOSED = "issue_closed"
    ISSUE_EDITED = "issue_edited"
    COMMENT_CREATED = "comment_created"
    COMMENT_EDITED = "comment_edited"


@dataclass(frozen=True, slots=True)
class TriggerEvent:
    kind: EventKind
    actor: str
    """Login of whoever caused the event (opener, commenter, editor)."""
    actor_association: str
    actor_is_bot: bool
    issue_author: str
    issue_author_association: str
    issue_open: bool
    is_pull_request: bool
    body: str
    """Issue body for issue events, comment body for comment events."""


@dataclass(frozen=True, slots=True)
class RateCounters:
    actor_triggers_last_hour: int
    """Accepted triggers by the event's actor within ``AUTHOR_RATE_WINDOW``, counted by login
    across every repository. Only triggers from repositories where the actor is not a
    Maintainer are counted; the exemption itself follows the event's own repository."""


@dataclass(frozen=True, slots=True)
class TriggerInput:
    event: TriggerEvent
    issue_state: IssueState | None
    """The issue's workflow state, ``None`` when kibitzbot has not seen the issue."""
    counters: RateCounters
    profile: ProjectProfile
    mention: str
    """How the bot is @-mentioned, e.g. ``@kibitzbot``."""
    closed_by_bot: bool = False
    """The issue's latest close was kibitzbot's: it executed a close and the issue is not yet
    marked never-close (after the mark, kibitzbot never closes it again)."""


class Action(StrEnum):
    IGNORE = "ignore"
    SKIP = "skip"
    """Ignore, but record the issue as ``skipped`` so a later Maintainer mention can start it."""
    TRIAGE = "triage"
    THROTTLED = "throttled"
    """Rate limit hit: no run, no reply, only counted."""


@dataclass(frozen=True, slots=True)
class Decision:
    action: Action
    reason: str
    counts_toward_limit: bool = False
    """The trigger counts against the actor's rolling limit (non-Maintainer actors)."""
    marks_no_close: bool = False
    """Mark the issue never-close, permanently: an issue kibitzbot closed was reopened. The
    triage it starts begins from scratch, in a new session."""


def decide(inp: TriggerInput) -> Decision:
    event = inp.event
    if event.is_pull_request:
        return Decision(Action.IGNORE, "pull request")
    if event.actor_is_bot:
        return Decision(Action.IGNORE, "bot event")
    if not event.issue_open:
        return Decision(Action.IGNORE, "issue is closed")

    if event.kind is EventKind.ISSUE_OPENED:
        if inp.issue_state is not None:
            return Decision(Action.IGNORE, f"issue already {inp.issue_state}")
        if is_maintainer(event.actor_association) and not inp.profile.triage_maintainer_issues:
            return Decision(Action.SKIP, "opened by a Maintainer")
        return _rate_limited(inp, Decision(Action.TRIAGE, "new issue"))

    if event.kind is EventKind.ISSUE_REOPENED:
        if not inp.closed_by_bot:
            return Decision(Action.IGNORE, "reopened; kibitzbot did not close it")
        # Not rate limited: the never-close mark it sets means this happens once per issue.
        return Decision(Action.TRIAGE, "reopened after kibitzbot closed it", marks_no_close=True)

    if event.kind is EventKind.COMMENT_CREATED and _is_skipped(inp):
        if is_maintainer(event.actor_association) and _mentions(event.body, inp.mention):
            return Decision(Action.TRIAGE, "Maintainer mention on a skipped issue")
        return Decision(Action.IGNORE, "skipped issue")

    return Decision(Action.IGNORE, f"no rule for {event.kind}")


def _is_skipped(inp: TriggerInput) -> bool:
    if inp.issue_state is IssueState.SKIPPED:
        return True
    # An issue opened before kibitzbot saw it is skipped by the same Maintainer rule.
    return (
        inp.issue_state is None
        and is_maintainer(inp.event.issue_author_association)
        and not inp.profile.triage_maintainer_issues
    )


def _rate_limited(inp: TriggerInput, decision: Decision) -> Decision:
    if is_maintainer(inp.event.actor_association):
        return decision
    if inp.counters.actor_triggers_last_hour >= AUTHOR_RATE_LIMIT:
        return Decision(Action.THROTTLED, "author rate limit")
    return Decision(decision.action, decision.reason, counts_toward_limit=True)


def _mentions(body: str, mention: str) -> bool:
    return re.search(rf"(?<![\w/]){re.escape(mention)}(?![\w-])", body, re.IGNORECASE) is not None
