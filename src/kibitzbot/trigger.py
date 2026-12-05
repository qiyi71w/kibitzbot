"""Trigger policy: pure functions deciding what an issue event leads to.

``decide`` sees only its ``TriggerInput``: the event, the issue's workflow state, the
actors' author associations, the rate counters and the profile. It performs no I/O; the
caller gathers the inputs, applies the ``Decision`` and records rate-limited triggers.

Rules: new issues, the Maintainer @-mention on a skipped issue, the reopen of an issue
kibitzbot closed, the Reporter's new comment on an issue kibitzbot closed (which reopens
it), and the Follow-up events: a comment or comment edit by anyone but the bot, or a body
edit by the Reporter, on a triaged issue (or one whose triage is under way). Every other
event on a closed issue is ignored. An issue marked never-close is neither closed nor
reopened by kibitzbot again.

A Follow-up event starts the issue's merge window or resets it to ``MERGE_WINDOW``
(``Decision.run_at``); an author over the hourly limit, or a non-Maintainer on an issue
that used up its daily Follow-ups, is only counted and leaves the window alone.

When a window ends, ``plan_batch`` turns the events it collected into at most one
Follow-up run: each non-Maintainer author is checked against the hourly limit again and
charged once for the batch, the batch category is its highest author (Maintainer >
Reporter > third party) and only a third-party batch must pass the Quota reserve gate,
which the caller evaluates and passes in.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from kibitzbot.profile import ProjectProfile
from kibitzbot.quota import RunType
from kibitzbot.workflow_state import ACTIVE_STATES, IssueState

MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
"""Author associations of a Maintainer (collaborator or above)."""

AUTHOR_RATE_LIMIT = 3
AUTHOR_RATE_WINDOW = timedelta(hours=1)
ISSUE_FOLLOW_UP_LIMIT = 6
ISSUE_FOLLOW_UP_WINDOW = timedelta(hours=24)
MERGE_WINDOW = timedelta(minutes=10)

TRIAGED_STATES = frozenset({IssueState.REPORTED, IssueState.NEEDS_INFO})
"""States a Follow-up runs in: the issue was triaged and is still being worked on."""
FOLLOW_UP_STATES = TRIAGED_STATES | ACTIVE_STATES
"""States in which Follow-up events are collected. While a triage is queued or running the
window waits for it, so comments made meanwhile get a Follow-up once the triage is done
(the triage itself reads only the issue body)."""

MAINTAINER_PRIORITY = -1
"""Queue priority of a Maintainer batch: ahead of the other Follow-ups (and new issues)."""
FOLLOW_UP_PRIORITY = 0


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
    issue_follow_ups_last_day: int = 0
    """Follow-up runs of the event's issue within ``ISSUE_FOLLOW_UP_WINDOW``."""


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
    """kibitzbot closed the issue: it executed a close, or sent one whose outcome is unknown
    (``Store.bot_closed``). It only ever closes duplicates."""
    no_close: bool = False
    """The issue is marked never-close: it was reopened after kibitzbot closed it, and
    kibitzbot neither closes nor reopens it again."""
    now: datetime | None = None
    """When the event is handled; the comment and edit rules need it for ``run_at``."""


class Action(StrEnum):
    IGNORE = "ignore"
    SKIP = "skip"
    """Ignore, but record the issue as ``skipped`` so a later Maintainer mention can start it."""
    TRIAGE = "triage"
    REOPEN = "reopen"
    """Reopen the issue kibitzbot closed as a duplicate: its Reporter replied. The reopen
    runs no phase; once it is executed the issue is handled like a reopen by a Maintainer."""
    FOLLOW_UP = "follow_up"
    """Add the event to the issue's merge window, which then ends at ``run_at``."""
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
    run_at: datetime | None = None
    """``follow_up``: when the issue's merge window ends (now + ``MERGE_WINDOW``)."""


def decide(inp: TriggerInput) -> Decision:
    event = inp.event
    if event.is_pull_request:
        return Decision(Action.IGNORE, "pull request")
    if event.actor_is_bot:
        return Decision(Action.IGNORE, "bot event")
    if not event.issue_open:
        if (
            event.kind is EventKind.COMMENT_CREATED
            and event.actor.casefold() == event.issue_author.casefold()
            and inp.closed_by_bot
            and not inp.no_close
        ):
            # Not rate limited: executing the reopen marks the issue never-close.
            return Decision(Action.REOPEN, "Reporter replied after kibitzbot closed it")
        return Decision(Action.IGNORE, "issue is closed")

    if event.kind is EventKind.ISSUE_OPENED:
        if inp.issue_state is not None:
            return Decision(Action.IGNORE, f"issue already {inp.issue_state}")
        if is_maintainer(event.actor_association) and not inp.profile.triage_maintainer_issues:
            return Decision(Action.SKIP, "opened by a Maintainer")
        return _rate_limited(inp, Decision(Action.TRIAGE, "new issue"))

    if event.kind is EventKind.ISSUE_REOPENED:
        if not inp.closed_by_bot or inp.no_close:
            return Decision(Action.IGNORE, "reopened; kibitzbot did not close it")
        # Not rate limited: the never-close mark it sets means this happens once per issue.
        return Decision(Action.TRIAGE, "reopened after kibitzbot closed it", marks_no_close=True)

    if event.kind is EventKind.COMMENT_CREATED and _is_skipped(inp):
        if is_maintainer(event.actor_association) and _mentions(event.body, inp.mention):
            return Decision(Action.TRIAGE, "Maintainer mention on a skipped issue")
        return Decision(Action.IGNORE, "skipped issue")

    if event.kind in (EventKind.COMMENT_CREATED, EventKind.COMMENT_EDITED):
        return _follow_up(inp, "comment" if event.kind is EventKind.COMMENT_CREATED else "edit")
    if event.kind is EventKind.ISSUE_EDITED:
        if event.actor.casefold() != event.issue_author.casefold():
            return Decision(Action.IGNORE, "issue edited by someone other than the Reporter")
        return _follow_up(inp, "Reporter edit")

    return Decision(Action.IGNORE, f"no rule for {event.kind}")


def _follow_up(inp: TriggerInput, what: str) -> Decision:
    state = inp.issue_state
    if state not in FOLLOW_UP_STATES:
        return Decision(Action.IGNORE, f"no Follow-up on a {state or 'new'} issue")
    if inp.now is None:
        raise ValueError("the Follow-up rules need TriggerInput.now")
    if not is_maintainer(inp.event.actor_association):
        if inp.counters.actor_triggers_last_hour >= AUTHOR_RATE_LIMIT:
            return Decision(Action.THROTTLED, "author rate limit")
        if inp.counters.issue_follow_ups_last_day >= ISSUE_FOLLOW_UP_LIMIT:
            return Decision(Action.THROTTLED, "issue daily Follow-up limit")
    return Decision(Action.FOLLOW_UP, f"{what}: merge window", run_at=inp.now + MERGE_WINDOW)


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


# Merge window batches -----------------------------------------------------------------


class BatchCategory(StrEnum):
    """Who a batch is for: its highest author. Only third-party batches are gated."""

    MAINTAINER = "maintainer"
    REPORTER = "reporter"
    THIRD_PARTY = "third_party"


_CATEGORY_ORDER = (BatchCategory.MAINTAINER, BatchCategory.REPORTER, BatchCategory.THIRD_PARTY)


@dataclass(frozen=True, slots=True)
class BatchEvent:
    id: int
    actor: str
    association: str
    """The author's association in the issue's repository."""


@dataclass(frozen=True, slots=True)
class BatchInput:
    events: tuple[BatchEvent, ...]
    """The events the window collected, oldest first."""
    reporter: str
    author_triggers_last_hour: Mapping[str, int]
    """``RateCounters.actor_triggers_last_hour`` of each non-Maintainer author, by
    casefolded login."""
    issue_follow_ups_last_day: int
    third_party_allowed: bool
    """The Quota reserve gate lets a ``third_party_follow_up`` run start now."""


class BatchAction(StrEnum):
    RUN = "run"
    NONE = "none"
    """No event is left in the batch: nothing runs."""
    DEGRADED = "degraded"
    """A third-party batch below the Quota reserve: ignored, nobody is charged."""


@dataclass(frozen=True, slots=True)
class BatchPlan:
    action: BatchAction
    reason: str
    kept: tuple[int, ...] = ()
    """Events the run handles (``run``) or that were degraded (``degraded``)."""
    throttled: Mapping[int, str] = field(default_factory=dict)
    """Events removed by a rate limit, with the limit: only counted."""
    charged: tuple[str, ...] = ()
    """Authors charged one trigger each for the run (non-Maintainers only)."""
    category: BatchCategory | None = None
    run_type: RunType | None = None
    priority: int = FOLLOW_UP_PRIORITY


def category_of(event: BatchEvent, reporter: str) -> BatchCategory:
    if is_maintainer(event.association):
        return BatchCategory.MAINTAINER
    if event.actor.casefold() == reporter.casefold():
        return BatchCategory.REPORTER
    return BatchCategory.THIRD_PARTY


def plan_batch(inp: BatchInput) -> BatchPlan:
    """What one ended merge window runs, applying the limits once more at release.

    Maintainer events always stay. The issue's daily limit removes every other event once
    it is used up; otherwise each non-Maintainer author whose charge would exceed the
    hourly limit loses all their events, and the others are charged once for the batch.
    The caller applies the plan, including the charges, in one transaction, so windows of
    the same author on several issues cannot together exceed the limit.
    """
    kept: list[BatchEvent] = []
    throttled: dict[int, str] = {}
    charged: list[str] = []
    daily_used = inp.issue_follow_ups_last_day >= ISSUE_FOLLOW_UP_LIMIT
    for event in inp.events:
        if is_maintainer(event.association):
            kept.append(event)
            continue
        author = event.actor.casefold()
        if daily_used:
            throttled[event.id] = "issue daily Follow-up limit"
        elif author in charged:
            kept.append(event)
        elif inp.author_triggers_last_hour.get(author, 0) + 1 > AUTHOR_RATE_LIMIT:
            throttled[event.id] = "author rate limit"
        else:
            charged.append(author)
            kept.append(event)
    if not kept:
        return BatchPlan(BatchAction.NONE, "no event left in the batch", throttled=throttled)
    category = min((category_of(event, inp.reporter) for event in kept), key=_CATEGORY_ORDER.index)
    ids = tuple(event.id for event in kept)
    if category is BatchCategory.THIRD_PARTY:
        if not inp.third_party_allowed:
            return BatchPlan(
                BatchAction.DEGRADED,
                "third-party batch below the Quota reserve",
                kept=ids,
                throttled=throttled,
                category=category,
            )
        run_type = RunType.THIRD_PARTY_FOLLOW_UP
    else:
        run_type = RunType.FOLLOW_UP
    return BatchPlan(
        BatchAction.RUN,
        f"{category.value} batch",
        kept=ids,
        throttled=throttled,
        charged=tuple(charged),
        category=category,
        run_type=run_type,
        priority=MAINTAINER_PRIORITY
        if category is BatchCategory.MAINTAINER
        else FOLLOW_UP_PRIORITY,
    )
