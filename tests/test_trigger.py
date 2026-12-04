"""Trigger policy rules for new issues and Maintainer mentions (pure function)."""

from __future__ import annotations

import dataclasses

import pytest

from kibitzbot.profile import Platform, ProjectProfile, WriteStage
from kibitzbot.trigger import (
    Action,
    EventKind,
    RateCounters,
    TriggerEvent,
    TriggerInput,
    decide,
)
from kibitzbot.workflow_state import IssueState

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
) -> tuple[Action, bool]:
    decision = decide(TriggerInput(event, state, RateCounters(recent), profile, "@kibitzbot"))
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
        (MENTION, IssueState.REPORTED, 0, (Action.IGNORE, False)),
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
