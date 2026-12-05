"""Trigger policy rules: new issues, Maintainer mentions, Follow-up events and the batch a
merge window releases (pure functions)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest

from kibitzbot.profile import Platform, ProjectProfile, WriteStage
from kibitzbot.quota import RunType
from kibitzbot.trigger import (
    MERGE_WINDOW,
    Action,
    BatchAction,
    BatchCategory,
    BatchEvent,
    BatchInput,
    EventKind,
    RateCounters,
    TriggerEvent,
    TriggerInput,
    decide,
    plan_batch,
)
from kibitzbot.workflow_state import IssueState

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

PROFILE = ProjectProfile(
    repo="example/widgets",
    exec_image="python:3.12-slim",
    reproduction_platforms=(Platform.LINUX,),
    label_map={},
    write_stage=WriteStage.SHADOW,
)

OPENED = TriggerEvent(
    kind=EventKind.ISSUE_OPENED,
    actor="reporter",
    actor_association="NONE",
    actor_is_bot=False,
    issue_author="reporter",
    issue_author_association="NONE",
    issue_open=True,
    is_pull_request=False,
    body="It crashes.",
)
MENTION = dataclasses.replace(
    OPENED,
    kind=EventKind.COMMENT_CREATED,
    actor="maint",
    actor_association="MEMBER",
    issue_author="maint",
    issue_author_association="MEMBER",
    body="@kibitzbot please triage",
)


def opened(**changes: object) -> TriggerEvent:
    return dataclasses.replace(OPENED, **changes)


def mention(**changes: object) -> TriggerEvent:
    return dataclasses.replace(MENTION, **changes)


def run(
    event: TriggerEvent,
    state: IssueState | None = None,
    recent: int = 0,
    profile: ProjectProfile = PROFILE,
    daily: int = 0,
) -> tuple[Action, bool]:
    decision = decide(
        TriggerInput(event, state, RateCounters(recent, daily), profile, "@kibitzbot", now=NOW)
    )
    return decision.action, decision.counts_toward_limit


SKIPPED = IssueState.SKIPPED


@pytest.mark.parametrize(
    ("event", "state", "recent", "expected"),
    [
        (OPENED, None, 0, (Action.TRIAGE, True)),
        (OPENED, None, 2, (Action.TRIAGE, True)),
        (OPENED, None, 3, (Action.THROTTLED, False)),
        (OPENED, IssueState.REPORTED, 0, (Action.IGNORE, False)),
        (opened(issue_open=False), None, 0, (Action.IGNORE, False)),
        (opened(is_pull_request=True), None, 0, (Action.IGNORE, False)),
        (opened(actor_is_bot=True), None, 0, (Action.IGNORE, False)),
        (opened(actor_association="OWNER"), None, 0, (Action.SKIP, False)),
        (opened(actor_association="COLLABORATOR"), None, 9, (Action.SKIP, False)),
        (opened(actor_association="CONTRIBUTOR"), None, 0, (Action.TRIAGE, True)),
        (MENTION, SKIPPED, 0, (Action.TRIAGE, False)),
        (MENTION, None, 0, (Action.TRIAGE, False)),
        (MENTION, IssueState.REPORTED, 0, (Action.FOLLOW_UP, False)),
        (mention(actor_association="NONE"), SKIPPED, 0, (Action.IGNORE, False)),
        (mention(body="email me at a@kibitzbot.dev"), SKIPPED, 0, (Action.IGNORE, False)),
        (mention(body="@kibitzbotx hi"), SKIPPED, 0, (Action.IGNORE, False)),
        (mention(body="ping @KibitzBot."), SKIPPED, 0, (Action.TRIAGE, False)),
        (mention(issue_open=False), SKIPPED, 0, (Action.IGNORE, False)),
        (mention(actor_is_bot=True), SKIPPED, 0, (Action.IGNORE, False)),
    ],
)
def test_rules(
    event: TriggerEvent, state: IssueState | None, recent: int, expected: tuple[Action, bool]
) -> None:
    assert run(event, state, recent) == expected


def test_profile_can_opt_in_to_maintainer_issues() -> None:
    profile = dataclasses.replace(PROFILE, triage_maintainer_issues=True)
    maintainer_issue = opened(actor_association="MEMBER")

    assert run(maintainer_issue, profile=profile) == (Action.TRIAGE, False)
    assert run(maintainer_issue, recent=5, profile=profile) == (Action.TRIAGE, False)


COMMENT = dataclasses.replace(OPENED, kind=EventKind.COMMENT_CREATED, body="Still broken on 1.2")
REPORTED = IssueState.REPORTED


def comment(**changes: object) -> TriggerEvent:
    return dataclasses.replace(COMMENT, **changes)


@pytest.mark.parametrize(
    ("event", "state", "recent", "daily", "expected"),
    [
        (COMMENT, REPORTED, 0, 0, Action.FOLLOW_UP),
        (COMMENT, IssueState.NEEDS_INFO, 0, 0, Action.FOLLOW_UP),
        (comment(kind=EventKind.COMMENT_EDITED), REPORTED, 0, 0, Action.FOLLOW_UP),
        (comment(kind=EventKind.ISSUE_EDITED), REPORTED, 0, 0, Action.FOLLOW_UP),
        # Only the Reporter's body edits count.
        (comment(kind=EventKind.ISSUE_EDITED, actor="other"), REPORTED, 0, 0, Action.IGNORE),
        (comment(actor="other"), REPORTED, 0, 0, Action.FOLLOW_UP),
        # A triage under way: the window collects and waits for it.
        (COMMENT, IssueState.QUEUED, 0, 0, Action.FOLLOW_UP),
        (COMMENT, IssueState.REPRODUCING, 0, 0, Action.FOLLOW_UP),
        (COMMENT, IssueState.STOPPED, 0, 0, Action.IGNORE),
        (COMMENT, IssueState.FAILED, 0, 0, Action.IGNORE),
        (COMMENT, None, 0, 0, Action.IGNORE),
        (comment(actor_is_bot=True), REPORTED, 0, 0, Action.IGNORE),
        (comment(issue_open=False), REPORTED, 0, 0, Action.IGNORE),
        # Limits: hourly per author, daily per issue; Maintainers are exempt from both.
        (COMMENT, REPORTED, 2, 0, Action.FOLLOW_UP),
        (COMMENT, REPORTED, 3, 0, Action.THROTTLED),
        (COMMENT, REPORTED, 0, 5, Action.FOLLOW_UP),
        (COMMENT, REPORTED, 0, 6, Action.THROTTLED),
        (comment(actor_association="COLLABORATOR"), REPORTED, 9, 9, Action.FOLLOW_UP),
        (comment(actor_association="OWNER"), REPORTED, 3, 6, Action.FOLLOW_UP),
        (comment(actor_association="CONTRIBUTOR"), REPORTED, 3, 0, Action.THROTTLED),
    ],
)
def test_follow_up_rules(
    event: TriggerEvent, state: IssueState | None, recent: int, daily: int, expected: Action
) -> None:
    assert run(event, state, recent, daily=daily) == (expected, False)


def test_follow_up_event_sets_the_window_end() -> None:
    decision = decide(
        TriggerInput(COMMENT, REPORTED, RateCounters(0), PROFILE, "@kibitzbot", now=NOW)
    )

    assert decision.run_at == NOW + MERGE_WINDOW


REPLY = comment(issue_open=False, body="Not a duplicate: mine fails on load.")
"""The Reporter's new comment on the closed issue."""


def reopen_rule(
    event: TriggerEvent, *, closed_by_bot: bool = True, no_close: bool = False
) -> Action:
    inp = TriggerInput(
        event,
        IssueState.CLOSED_DUPLICATE,
        RateCounters(9, 9),
        PROFILE,
        "@kibitzbot",
        closed_by_bot=closed_by_bot,
        no_close=no_close,
        now=NOW,
    )
    return decide(inp).action


def test_reporter_reply_reopens_an_issue_kibitzbot_closed() -> None:
    # Not rate limited: the counters above are past both limits.
    assert reopen_rule(REPLY) is Action.REOPEN
    assert reopen_rule(comment(issue_open=False, actor="REPORTER")) is Action.REOPEN


@pytest.mark.parametrize(
    ("event", "closed_by_bot", "no_close"),
    [
        (comment(issue_open=False, actor="bystander"), True, False),
        (comment(issue_open=False, actor="maint", actor_association="OWNER"), True, False),
        (comment(issue_open=False, kind=EventKind.COMMENT_EDITED), True, False),
        (comment(issue_open=False, kind=EventKind.ISSUE_EDITED), True, False),
        (comment(issue_open=False, actor_is_bot=True), True, False),
        # Closed by a person: a Maintainer, or after kibitzbot only drafted the close.
        (REPLY, False, False),
        # Reopened once already: never-close.
        (REPLY, True, True),
    ],
    ids=[
        "third-party",
        "maintainer",
        "reporter-edit",
        "reporter-body-edit",
        "bot",
        "closed-by-a-person",
        "never-close",
    ],
)
def test_other_events_on_a_closed_issue_are_ignored(
    event: TriggerEvent, closed_by_bot: bool, no_close: bool
) -> None:
    assert reopen_rule(event, closed_by_bot=closed_by_bot, no_close=no_close) is Action.IGNORE


def test_reopen_by_a_maintainer_triages_only_an_issue_kibitzbot_closed_once() -> None:
    reopened = comment(kind=EventKind.ISSUE_REOPENED, actor="maint", actor_association="OWNER")

    assert reopen_rule(reopened) is Action.TRIAGE
    assert reopen_rule(reopened, closed_by_bot=False) is Action.IGNORE
    assert reopen_rule(reopened, no_close=True) is Action.IGNORE


def batch(
    *events: tuple[str, str],
    counts: dict[str, int] | None = None,
    daily: int = 0,
    allowed: bool = True,
) -> BatchInput:
    return BatchInput(
        events=tuple(BatchEvent(i, actor, assoc) for i, (actor, assoc) in enumerate(events, 1)),
        reporter="reporter",
        author_triggers_last_hour=counts or {},
        issue_follow_ups_last_day=daily,
        third_party_allowed=allowed,
    )


MAINT = ("maint", "MEMBER")
REP = ("reporter", "NONE")
THIRD = ("bystander", "NONE")


@pytest.mark.parametrize(
    ("inp", "category", "run_type", "priority"),
    [
        (batch(THIRD, MAINT), BatchCategory.MAINTAINER, RunType.FOLLOW_UP, -1),
        (batch(THIRD, REP), BatchCategory.REPORTER, RunType.FOLLOW_UP, 0),
        # The Reporter's batch is not gated, even below the Quota reserve.
        (batch(THIRD, REP, allowed=False), BatchCategory.REPORTER, RunType.FOLLOW_UP, 0),
        (batch(THIRD), BatchCategory.THIRD_PARTY, RunType.THIRD_PARTY_FOLLOW_UP, 0),
        (batch(("reporter", "OWNER")), BatchCategory.MAINTAINER, RunType.FOLLOW_UP, -1),
    ],
)
def test_batch_category_is_its_highest_author(
    inp: BatchInput, category: BatchCategory, run_type: RunType, priority: int
) -> None:
    plan = plan_batch(inp)

    assert plan.action is BatchAction.RUN
    assert (plan.category, plan.run_type, plan.priority) == (category, run_type, priority)


def test_third_party_batch_below_the_reserve_is_degraded_and_charges_nobody() -> None:
    plan = plan_batch(batch(THIRD, THIRD, allowed=False))

    assert plan.action is BatchAction.DEGRADED
    assert plan.charged == ()
    assert plan.kept == (1, 2)


def test_each_author_is_charged_once_and_rechecked_at_release() -> None:
    plan = plan_batch(
        batch(REP, THIRD, REP, MAINT, counts={"reporter": 2, "bystander": 3}),
    )

    assert plan.action is BatchAction.RUN
    assert plan.kept == (1, 3, 4)
    assert plan.throttled == {2: "author rate limit"}
    assert plan.charged == ("reporter",)
    assert plan.category is BatchCategory.MAINTAINER


def test_used_up_daily_limit_leaves_only_maintainer_events() -> None:
    assert plan_batch(batch(REP, MAINT, daily=6)).kept == (2,)
    plan = plan_batch(batch(REP, THIRD, daily=6))
    assert plan.action is BatchAction.NONE
    assert set(plan.throttled) == {1, 2}
    assert plan.charged == ()
