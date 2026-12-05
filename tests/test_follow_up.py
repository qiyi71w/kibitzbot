"""Follow-up end to end: merge windows, limits, the Quota reserve, Verdict fields, the
Maintainer stop, labels, language and retention.

Each test triages an issue from a signed webhook with the fake runner, then delivers
comments or edits, lets the merge window end and asserts the Follow-up's runner calls,
GitHub writes and issue state.
"""

from __future__ import annotations

import dataclasses
import os
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import REPORTER, SHADOW, TARGET, Env, profile_yaml, write_config
from kibitzbot.config import ConfigError, RunnerConfig, load_config
from kibitzbot.issue import ChangeKind
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.quota import RunType
from kibitzbot.retention import RetentionSweeper
from kibitzbot.service import container_runner, retention_sweeper, runtime_config
from kibitzbot.store import FollowUpStatus, JobKind, JobStatus, Lane
from kibitzbot.testing.fake_quota import FakeQuotaReader, login_required, quota_reading
from kibitzbot.testing.fake_runner import (
    FAKE_CONVERSATION_ID,
    classification_verdict,
    failed,
    follow_up_verdict,
    reproduction_verdict,
    succeeded,
)
from kibitzbot.testing.webhooks import issue_closed, issue_comment, issue_edited, issue_reopened
from kibitzbot.trigger import MERGE_WINDOW
from kibitzbot.verdict import (
    ClassificationChange,
    MaintainerStop,
    Primary,
    Priority,
    ReproductionOutcome,
)
from test_writes import fail_once

MAINTAINER = "maint"
BYSTANDER = "bystander"
NO_REPRO = classification_verdict(needs_reproduction=False)
NEEDS_REPRO = classification_verdict()


def triaged(
    env: Env,
    *numbers: int,
    stage: str = "comments",
    classification: object = NO_REPRO,
    script: list | None = None,
) -> None:
    """Triage the issues (one Classification each) at ``stage``; ``script`` replaces the
    runner script when the triage needs more phases."""
    env.set_profile(stage=stage)
    numbers = numbers or (1,)
    env.start(script or [(Phase.CLASSIFICATION, succeeded(classification))] * len(numbers))
    for number in numbers:
        env.open_issue(number, author=reporter_of(number))
    env.step()
    for number in numbers:
        assert env.state(TARGET, number) in ("reported", "needs-info")


def reporter_of(number: int) -> str:
    return REPORTER if number == 1 else f"{REPORTER}{number}"


def comment(
    env: Env,
    author: str,
    body: str,
    *,
    association: str = "NONE",
    number: int = 1,
    edit_of: int | None = None,
) -> int:
    """Post (or, with ``edit_of``, edit) a comment on fake GitHub and deliver its webhook."""
    if edit_of is None:
        posted = env.github.add_comment(
            TARGET, number, author=author, body=body, association=association
        )
        comment_id, action = posted["id"], "created"
    else:
        for existing in env.github.comments_of(TARGET, number):
            if existing["id"] == edit_of:
                existing["body"] = body
        comment_id, action = edit_of, "edited"
    env.deliver(
        "issue_comment",
        issue_comment(
            TARGET,
            number,
            author,
            body,
            association=association,
            issue_author=reporter_of(number),
            comment_id=comment_id,
            action=action,
        ),
    )
    return comment_id


def follow_ups(env: Env) -> list:
    return [call for call in env.runner.calls if call.phase is Phase.FOLLOW_UP]


def release(env: Env) -> None:
    env.step()
    env.clock.advance(MERGE_WINDOW)
    env.step()


def comment_bodies(env: Env, number: int = 1) -> list[str]:
    return [c["body"] for c in env.github.comments_of(TARGET, number) if c["user"]["type"] == "Bot"]


def ample_quota(env: Env, remaining: float = 0.95) -> FakeQuotaReader:
    now = env.clock.now
    reader = FakeQuotaReader(
        quota_reading(
            remaining,
            remaining,
            weekly_reset=now + timedelta(days=7),
            five_hour_reset=now + timedelta(hours=5),
        )
    )
    env.quota = reader
    return reader


# Merge window ---------------------------------------------------------------------------


def test_each_event_resets_the_window_and_the_batch_runs_once(env: Env) -> None:
    triaged(env)
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict()))])
    first = comment(env, REPORTER, "Fails on 1.2 too")
    env.step()
    assert env.store.window(TARGET, 1) == env.clock.now + MERGE_WINDOW

    env.clock.advance(timedelta(minutes=6))
    comment(env, BYSTANDER, "Same here on Linux")
    env.clock.advance(timedelta(minutes=6))
    env.step()  # 12 minutes after the first comment: the reset window is still open
    assert follow_ups(env) == []

    comment(env, REPORTER, "Fails on 1.2 and 1.3", edit_of=first)
    env.deliver("issues", issue_edited(TARGET, 1, REPORTER, "Steps: run the parser twice."))
    env.step()
    env.clock.advance(MERGE_WINDOW - timedelta(seconds=1))
    env.step()
    assert follow_ups(env) == []
    env.clock.advance(timedelta(seconds=1))
    env.step()

    [call] = follow_ups(env)
    assert call.session_ref.conversation_id == FAKE_CONVERSATION_ID
    assert [(c.kind, c.author, c.body) for c in call.issue.changes] == [
        (ChangeKind.COMMENT, BYSTANDER, "Same here on Linux"),
        (ChangeKind.COMMENT, REPORTER, "Fails on 1.2 and 1.3"),
        (ChangeKind.BODY_EDITED, REPORTER, "Steps: run the parser twice."),
    ]
    assert env.store.window(TARGET, 1) is None


def test_body_edits_by_others_and_bot_comments_open_no_window(env: Env) -> None:
    triaged(env)
    env.deliver("issues", issue_edited(TARGET, 1, MAINTAINER, "Edited by a maintainer."))
    comment(env, "kibitzbot[bot]", "bot text")
    env.step()

    assert env.store.window(TARGET, 1) is None


def test_title_only_edit_by_the_reporter_opens_no_window(env: Env) -> None:
    triaged(env)
    edit = issue_edited(TARGET, 1, REPORTER, "Steps: run the parser on the attached sample.")
    edit["changes"] = {"title": {"from": "Parser fails"}}
    env.deliver("issues", edit)
    env.step()

    assert env.store.window(TARGET, 1) is None
    assert env.store.follow_up_events(TARGET, 1) == []


# Authors, limits and the Quota reserve ----------------------------------------------------


def test_author_over_the_hourly_limit_is_counted_and_does_not_reset_the_window(
    env: Env,
) -> None:
    triaged(env)
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict()))])
    for _ in range(3):  # the bystander's hourly triggers, used elsewhere
        env.store.log_trigger("example/other", BYSTANDER, env.clock.now, accepted=True)
    comment(env, REPORTER, "Fails on 1.2 too")
    env.step()
    due = env.store.window(TARGET, 1)

    env.clock.advance(timedelta(minutes=5))
    comment(env, BYSTANDER, "Me too")
    env.step()
    assert env.store.window(TARGET, 1) == due
    [throttled] = env.store.follow_up_events(TARGET, 1, FollowUpStatus.THROTTLED)
    assert throttled.actor == BYSTANDER

    env.clock.advance(timedelta(minutes=5))
    env.step()
    [call] = follow_ups(env)
    assert [c.author for c in call.issue.changes] == [REPORTER]


def test_mixed_batch_takes_the_highest_category_and_charges_each_author_once(
    env: Env,
) -> None:
    triaged(env)
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict()))])
    comment(env, BYSTANDER, "Also seen here")
    comment(env, BYSTANDER, "And with the sample file")
    comment(env, MAINTAINER, "Which version?", association="MEMBER")
    release(env)

    [job] = [j for j in env.store.jobs(JobStatus.DONE) if j.kind is JobKind.FOLLOW_UP]
    assert (job.run_type.value, job.priority) == ("follow_up", -1)
    assert env.store.count_triggers(BYSTANDER, env.clock.now - timedelta(hours=1)) == 1
    assert env.store.count_triggers(MAINTAINER, env.clock.now - timedelta(hours=1)) == 0
    assert len(follow_ups(env)[0].issue.changes) == 3


def test_windows_of_one_author_on_four_issues_run_only_within_the_hourly_limit(
    env: Env,
) -> None:
    ample_quota(env)
    triaged(env, 1, 2, 3, 4)
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict()))] * 3)
    for number in (1, 2, 3, 4):
        comment(env, BYSTANDER, f"Seen on #{number} too", number=number)
    release(env)

    assert sorted(call.issue.number for call in follow_ups(env)) == [1, 2, 3]
    [event] = env.store.follow_up_events(TARGET, 4)
    assert (event.status, event.note) == (FollowUpStatus.THROTTLED, "author rate limit")
    assert env.store.count_triggers(BYSTANDER, env.clock.now - timedelta(hours=1)) == 3


def test_issue_daily_limit_throttles_everyone_but_maintainers(env: Env) -> None:
    triaged(env)
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict()))])
    for _ in range(6):  # six Follow-up runs of the issue within the last 24 hours
        job = env.store.enqueue(Lane.LIVE, JobKind.FOLLOW_UP, TARGET, 1, "earlier", env.clock.now)
        env.store.start_run(env.store.job(job), Phase.FOLLOW_UP, None, None, env.clock.now)
        env.store.finish_job(job, "reported", env.clock.now)
    comment(env, REPORTER, "Any news?")
    env.step()
    assert env.store.window(TARGET, 1) is None

    comment(env, MAINTAINER, "Looking at it now.", association="OWNER")
    release(env)

    [call] = follow_ups(env)
    assert [c.author for c in call.issue.changes] == [MAINTAINER]


def test_daily_limit_counts_a_follow_up_when_it_runs_not_when_it_was_queued(env: Env) -> None:
    triaged(env)
    # Queued two days ago, run only now (the login had expired meanwhile): today's run.
    env.store.enqueue(
        Lane.LIVE,
        JobKind.FOLLOW_UP,
        TARGET,
        1,
        "merge window (reporter batch)",
        env.clock.now - timedelta(days=2),
        run_type=RunType.FOLLOW_UP,
    )
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict()))] * 6)
    env.step()
    for n in range(5):
        comment(env, MAINTAINER, f"Checked again ({n}).", association="OWNER")
        release(env)
    assert len(follow_ups(env)) == 6

    comment(env, BYSTANDER, "Me too")
    env.step()

    assert env.store.window(TARGET, 1) is None
    [event] = env.store.follow_up_events(TARGET, 1, FollowUpStatus.THROTTLED)
    assert (event.actor, event.note) == (BYSTANDER, "issue daily Follow-up limit")


def test_third_party_batch_below_the_reserve_is_degraded_but_the_reporter_runs(
    env: Env,
) -> None:
    ample_quota(env, remaining=0.15)  # weekly reserve 0.20 with 7 days left
    triaged(env, 1, 2)
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict()))])
    comment(env, BYSTANDER, "Me too", number=1)
    comment(env, reporter_of(2), "It also fails with the sample file", number=2)
    release(env)

    assert [call.issue.number for call in follow_ups(env)] == [2]
    [event] = env.store.follow_up_events(TARGET, 1)
    assert event.status is FollowUpStatus.DEGRADED
    assert env.store.count_triggers(BYSTANDER, env.clock.now - timedelta(hours=1)) == 0


def test_maintainer_batches_run_before_other_follow_ups(env: Env) -> None:
    triaged(env, 1, 2)
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict()))] * 2)
    comment(env, REPORTER, "Still failing", number=1)
    env.step()
    env.clock.advance(timedelta(minutes=1))
    comment(env, MAINTAINER, "Confirmed on main", association="COLLABORATOR", number=2)
    env.step()
    env.clock.advance(MERGE_WINDOW)
    env.step()

    assert [call.issue.number for call in follow_ups(env)] == [2, 1]


def test_batch_released_while_a_follow_up_waits_to_resume_gets_its_own_follow_up(
    env: Env,
) -> None:
    quota = ample_quota(env)
    signed_in = quota.reading
    triaged(env)
    comment(env, REPORTER, "Still failing on 1.3.")
    env.start(
        [
            (Phase.FOLLOW_UP, succeeded(follow_up_verdict(rerun_reproduction=True))),
            (Phase.REPRODUCTION, failed(ErrorKind.AUTH_FAILED)),
        ]
    )
    release(env)
    [waiting] = env.store.jobs(JobStatus.QUEUED)  # its Follow-up Verdict is stored

    # Still signed out when the window of a Maintainer's comment ends.
    quota.reading = login_required()
    comment(env, MAINTAINER, "This is by design.", association="OWNER")
    release(env)
    quota.reading = signed_in
    env.start(
        [
            (Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED)),
            (Phase.FOLLOW_UP, succeeded(follow_up_verdict(reply_needed=True))),
        ]
    )
    env.clock.advance(timedelta(minutes=6))
    env.step()
    env.step()

    assert [e.body for e in env.store.follow_up_batch(waiting.id)] == ["Still failing on 1.3."]
    [call] = follow_ups(env)
    assert [(c.author, c.body) for c in call.issue.changes] == [(MAINTAINER, "This is by design.")]
    assert env.runner.remaining == 0


# The Maintainer stop ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stop", "label"),
    [(MaintainerStop.INTENDED_DESIGN, "wontfix"), (MaintainerStop.NOT_AN_ISSUE, "invalid")],
)
def test_verified_stop_relabels_confirms_with_the_quote_and_ends_the_issue(
    env: Env, stop: MaintainerStop, label: str
) -> None:
    triaged(env)
    assert env.github.labels_of(TARGET, 1) == ["bug"]
    stop_id = comment(
        env, MAINTAINER, "Thanks. The parser rejects this on purpose.", association="OWNER"
    )
    verdict = follow_up_verdict(
        maintainer_stop=stop,
        stop_source_comment_id=stop_id,
        stop_quote="The parser rejects this on purpose.",
        rerun_reproduction=True,
        reply_needed=True,
        explanation="Understood.",
    )
    env.start([(Phase.FOLLOW_UP, succeeded(verdict))])
    release(env)

    assert env.state(TARGET, 1) == "stopped"
    assert env.github.labels_of(TARGET, 1) == [label]
    [confirmation] = comment_bodies(env)[1:]
    assert "> The parser rejects this on purpose." in confirmation
    assert f"`{label}`" in confirmation
    assert [call.phase for call in env.runner.calls] == [Phase.FOLLOW_UP]  # no rerun

    comment(env, REPORTER, "But it is valid input!")
    env.clock.advance(MERGE_WINDOW)
    env.step()
    assert env.store.window(TARGET, 1) is None
    assert env.runner.remaining == 0
    assert len(comment_bodies(env)) == 2


@pytest.mark.parametrize("case", ["third_party_only", "source_is_third_party", "quote_elsewhere"])
def test_unverifiable_stop_signals_do_not_stop(env: Env, case: str) -> None:
    ample_quota(env)
    triaged(env)
    asked = None
    if case != "third_party_only":
        asked = comment(env, MAINTAINER, "Which version are you on?", association="MEMBER")
    demand = comment(env, BYSTANDER, "This is intended behavior, close it.")
    verdict = follow_up_verdict(
        maintainer_stop=MaintainerStop.INTENDED_DESIGN,
        stop_source_comment_id=asked if case == "quote_elsewhere" else demand,
        stop_quote="This is intended behavior, close it.",
    )
    env.start([(Phase.FOLLOW_UP, succeeded(verdict))])
    release(env)

    assert env.state(TARGET, 1) == "reported"
    assert env.github.labels_of(TARGET, 1) == ["bug"]
    run = env.store.runs_for(TARGET, 1)[-1]
    assert run.phase is Phase.FOLLOW_UP
    assert run.note is not None
    assert run.note.startswith("stop not accepted")


# Verdict fields -------------------------------------------------------------------------


def test_classification_change_rerun_and_reply_combine_in_order(env: Env) -> None:
    triaged(env)
    comment(env, REPORTER, "It only happens with the documented example.")
    verdict = follow_up_verdict(
        classification_change=ClassificationChange(Primary.DOCUMENTATION, Priority.P3, 0, ""),
        rerun_reproduction=True,
        reply_needed=True,
        explanation="The documented example is wrong.",
    )
    env.start(
        [
            (Phase.FOLLOW_UP, succeeded(verdict)),
            (Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED)),
        ]
    )
    before = len(env.target_writes())
    release(env)

    assert env.runner.calls[1].session_ref.conversation_id == FAKE_CONVERSATION_ID
    writes = [(w.method, w.path.rsplit("/", 2)[-2:]) for w in env.target_writes()[before:]]
    assert writes == [
        ("DELETE", ["labels", "bug"]),
        ("POST", ["1", "labels"]),
        ("POST", ["1", "comments"]),
    ]
    assert env.github.labels_of(TARGET, 1) == ["documentation"]
    reply = comment_bodies(env)[-1]
    assert "**Classification:** `documentation`" in reply
    assert "**Reproduction:** reproduced" in reply
    assert "The documented example is wrong." in reply
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert (record.state.value, record.classification) == ("reported", "documentation")


def test_change_between_classifications_mapped_to_one_label_writes_no_label(
    env: Env,
) -> None:
    (env.profiles / "widgets.yaml").write_text(
        profile_yaml(TARGET, stage="comments").replace("proposal: null", "proposal: enhancement")
    )
    env.start(
        [
            (
                Phase.CLASSIFICATION,
                succeeded(
                    classification_verdict(primary=Primary.ENHANCEMENT, needs_reproduction=False)
                ),
            )
        ]
    )
    env.open_issue(1)
    env.step()
    assert env.github.labels_of(TARGET, 1) == ["enhancement"]
    comment(env, REPORTER, "To be precise, this is a design proposal.")
    change = ClassificationChange(Primary.PROPOSAL, Priority.NONE, 0, "")
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict(classification_change=change)))])
    before = len(env.target_writes())
    release(env)

    assert env.target_writes()[before:] == []
    assert env.github.labels_of(TARGET, 1) == ["enhancement"]
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.classification == "proposal"


def test_change_removes_only_the_label_kibitzbot_added(env: Env) -> None:
    triaged(env)
    labels = env.github.issues_of(TARGET)[1]["labels"]
    labels += [{"name": "help wanted"}, {"name": "question"}]  # added by a Maintainer
    comment(env, REPORTER, "Actually I only wanted to ask how to use it.")
    change = ClassificationChange(Primary.QUESTION, Priority.NONE, 0, "")
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict(classification_change=change)))])
    release(env)

    assert env.github.labels_of(TARGET, 1) == ["help wanted", "question"]
    deletes = [w.path for w in env.target_writes() if w.method == "DELETE"]
    assert deletes == [f"/repos/{TARGET}/issues/1/labels/bug"]


def test_shadow_draft_shows_the_whole_label_change(env: Env) -> None:
    triaged(env, stage="shadow")
    comment(env, REPORTER, "It is more of a feature request.")
    change = ClassificationChange(Primary.ENHANCEMENT, Priority.NONE, 0, "")
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict(classification_change=change)))])
    release(env)

    post = env.github.comments_of(SHADOW, 1)[-1]["body"]
    assert "Remove labels `bug`" in post
    assert "Add labels `enhancement`" in post
    assert env.target_writes() == []


def test_a_label_kibitzbot_only_drafted_is_never_removed(env: Env) -> None:
    triaged(env, stage="shadow")
    env.github.issues_of(TARGET)[1]["labels"].append({"name": "bug"})  # set by a Maintainer
    comment(env, REPORTER, "It is more of a feature request.")
    change = ClassificationChange(Primary.ENHANCEMENT, Priority.NONE, 0, "")
    env.set_profile(stage="labels")
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict(classification_change=change)))])
    release(env)

    assert env.github.labels_of(TARGET, 1) == ["bug", "enhancement"]
    assert [w for w in env.target_writes() if w.method == "DELETE"] == []


def test_change_keeps_the_label_a_maintainer_added_before_kibitzbot_did(env: Env) -> None:
    env.set_profile(stage="comments")
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.open_issue(1)
    env.github.issues_of(TARGET)[1]["labels"].append({"name": "bug"})  # before the triage
    env.step()
    assert env.github.labels_of(TARGET, 1) == ["bug"]
    comment(env, REPORTER, "It is more of a feature request.")
    change = ClassificationChange(Primary.ENHANCEMENT, Priority.NONE, 0, "")
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict(classification_change=change)))])
    release(env)

    assert env.github.labels_of(TARGET, 1) == ["bug", "enhancement"]
    assert [w for w in env.target_writes() if w.method == "DELETE"] == []


@pytest.mark.parametrize("maintainer_first", [False, True])
def test_label_add_whose_response_was_lost_keeps_its_owner(
    env: Env, maintainer_first: bool
) -> None:
    env.set_profile(stage="comments")
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.open_issue(1)
    if maintainer_first:
        env.github.issues_of(TARGET)[1]["labels"].append({"name": "bug"})
    fail_once(env, "POST", f"/repos/{TARGET}/issues/1/labels", lose_response=True)
    env.step()  # GitHub adds the label; the response never arrives and the job goes back
    env.step()  # the job resumes and retries the label write
    assert env.state(TARGET, 1) == "reported"
    assert env.github.labels_of(TARGET, 1) == ["bug"]
    comment(env, REPORTER, "It is more of a feature request.")
    change = ClassificationChange(Primary.ENHANCEMENT, Priority.NONE, 0, "")
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict(classification_change=change)))])
    release(env)

    kept = ["bug"] if maintainer_first else []
    assert env.github.labels_of(TARGET, 1) == [*kept, "enhancement"]


@pytest.mark.parametrize(("status", "kept"), [(422, ["bug"]), (502, [])])
def test_label_a_maintainer_adds_after_github_refused_kibitzbots_add_stays_theirs(
    env: Env, status: int, kept: list[str]
) -> None:
    env.set_profile(stage="comments")
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.open_issue(1)
    fail_once(env, "POST", f"/repos/{TARGET}/issues/1/labels", status=status)
    env.step()  # GitHub answers the label add with an error without applying it
    assert env.github.labels_of(TARGET, 1) == []
    env.github.issues_of(TARGET)[1]["labels"].append({"name": "bug"})  # a Maintainer
    env.step()  # the job resumes and retries the label write
    assert env.state(TARGET, 1) == "reported"
    comment(env, REPORTER, "It is more of a feature request.")
    change = ClassificationChange(Primary.ENHANCEMENT, Priority.NONE, 0, "")
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict(classification_change=change)))])
    release(env)

    # A refusal (4xx) left nothing of kibitzbot's; after a 5xx the outcome is unknown and
    # the label stays counted as kibitzbot's, as after a lost answer.
    assert env.github.labels_of(TARGET, 1) == [*kept, "enhancement"]


def test_needs_info_then_reporter_reply_reruns_the_reproduction(env: Env) -> None:
    needs_info = reproduction_verdict(
        outcome=ReproductionOutcome.NEEDS_INFO, missing_info=("version",)
    )
    triaged(
        env,
        script=[
            (Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)),
            (Phase.REPRODUCTION, succeeded(needs_info)),
        ],
    )
    assert env.state(TARGET, 1) == "needs-info"
    comment(env, REPORTER, "Version 1.2 on Ubuntu 24.04.")
    verdict = follow_up_verdict(
        rerun_reproduction=True, recorded_context=("version 1.2", "Ubuntu 24.04")
    )
    env.start(
        [
            (Phase.FOLLOW_UP, succeeded(verdict)),
            (Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED)),
        ]
    )
    release(env)

    assert [call.phase for call in env.runner.calls] == [Phase.FOLLOW_UP, Phase.REPRODUCTION]
    rerun = env.runner.calls[1]
    assert rerun.session_ref.conversation_id == FAKE_CONVERSATION_ID
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.state.value == "reported"
    assert record.recorded_context == ("version 1.2", "Ubuntu 24.04")
    assert "**Reproduction:** reproduced" in comment_bodies(env)[-1]


def test_plus_one_gets_no_reply(env: Env) -> None:
    triaged(env)
    comment(env, REPORTER, "+1")
    env.start([(Phase.FOLLOW_UP, succeeded(follow_up_verdict(reply_needed=False)))])
    before = len(env.target_writes())
    release(env)

    assert len(follow_ups(env)) == 1
    assert env.target_writes()[before:] == []
    assert env.state(TARGET, 1) == "reported"


@pytest.mark.parametrize(
    ("bodies", "forced", "heading"),
    [
        (["It still fails."], None, "**Details:**"),
        (["还是不行 版本 1.2。"], None, "**说明:**"),
        (["还是不行。", "Sorry, English: still failing."], None, "**Details:**"),
        (["Still failing."], "zh-CN", "**说明:**"),
        (["还是不行 版本 1.2。"], "en", "**Details:**"),
    ],
)
def test_reply_language_follows_the_latest_human_comment_unless_forced(
    env: Env, bodies: list[str], forced: str | None, heading: str
) -> None:
    triaged(env)
    if forced:
        env.set_profile(stage="comments", extra=f"reply_language: {forced}\n")
    for body in bodies:
        comment(env, REPORTER, body)
    env.github.add_comment(TARGET, 1, author="kibitzbot[bot]", body="Bot text in English.")
    verdict = follow_up_verdict(reply_needed=True, explanation="Thanks.")
    env.start([(Phase.FOLLOW_UP, succeeded(verdict))])
    release(env)

    assert heading in comment_bodies(env)[-1]


def test_failed_follow_up_keeps_the_triage_state_and_writes_nothing(env: Env) -> None:
    triaged(env)
    comment(env, REPORTER, "Any update?")
    env.start([(Phase.FOLLOW_UP, failed(ErrorKind.SCHEMA_INVALID))])
    before = len(env.target_writes())
    release(env)

    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.state.value == "reported"
    assert record.last_error == "follow_up: schema_invalid"
    assert env.target_writes()[before:] == []


def test_failed_clone_fetch_keeps_the_triage_state_and_runs_no_follow_up(
    env: Env, tmp_path: Path
) -> None:
    triaged(env)
    comment(env, REPORTER, "Any update?")
    env.remotes = tmp_path / "no-remotes"
    env.start()
    before = len(env.target_writes())
    release(env)

    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.state.value == "reported"
    assert (record.last_error or "").startswith("clone pool: ")
    assert follow_ups(env) == []
    assert env.target_writes()[before:] == []


# Retention ------------------------------------------------------------------------------


def _session(root: Path, number: int) -> Path:
    path = root / "sessions" / "live" / "example" / "widgets" / str(number)
    (path / "conversations").mkdir(parents=True)
    (path / "conversations" / "c.db").write_bytes(b"conversation")
    return path


def _record(root: Path, run_id: str, age: timedelta, env: Env) -> Path:
    run = root / "records" / run_id
    run.mkdir(parents=True)
    stamp = (env.clock.now - age).timestamp()
    for name in ("agy.log", "exec.jsonl", "run.json"):
        (run / name).write_text("{}")
        os.utime(run / name, (stamp, stamp))
    return run


def test_retention_removes_expired_sessions_and_agy_logs_only(env: Env, tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    env.set_profile(stage="comments")
    env.start(
        [(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 4,
        retention=RetentionSweeper(root / "sessions", root / "records"),
    )
    for number in (1, 2, 3):
        env.open_issue(number, author=reporter_of(number))
    env.step()
    sessions = {number: _session(root, number) for number in (1, 2, 3)}
    env.deliver("issues", issue_closed(TARGET, 1, REPORTER))
    env.deliver("issues", issue_closed(TARGET, 3, MAINTAINER, issue_author=reporter_of(3)))
    env.deliver("issues", issue_reopened(TARGET, 3, MAINTAINER, issue_author=reporter_of(3)))
    env.step()

    env.clock.advance(timedelta(days=29))
    old = _record(root, "old", timedelta(days=15), env)
    recent = _record(root, "recent", timedelta(days=1), env)
    env.step()
    assert sessions[1].exists()
    assert not (old / "agy.log").exists()
    assert (old / "exec.jsonl").exists()
    assert (old / "run.json").exists()
    assert (recent / "agy.log").exists()

    env.clock.advance(timedelta(days=1, minutes=1))
    env.step()
    assert not sessions[1].exists()
    assert sessions[2].exists()
    assert sessions[3].exists()
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.conversation_id is None

    # Reopened and commented after its conversation is gone: triaged again from scratch.
    env.deliver("issues", issue_reopened(TARGET, 1, REPORTER))
    comment(env, REPORTER, "It is back in 2.0.")
    release(env)
    assert [call.phase for call in env.runner.calls[3:]] == [Phase.CLASSIFICATION]
    assert env.runner.calls[3].session_ref.conversation_id is None
    assert env.state(TARGET, 1) == "reported"


def test_retention_periods_are_configurable(env: Env) -> None:
    defaults = load_config(write_config(env, "http://127.0.0.1:9")).retention
    assert defaults.session_after_close == timedelta(days=30)
    assert defaults.agy_logs == timedelta(days=14)

    extra = "[retention]\nsession_days = 7\nagy_log_days = 2\n"
    config = load_config(write_config(env, "http://127.0.0.1:9", extra=extra)).retention
    assert config.session_after_close == timedelta(days=7)
    assert config.agy_logs == timedelta(days=2)


def test_retention_sweeps_the_container_runners_state_directory(env: Env) -> None:
    config = load_config(write_config(env, "http://127.0.0.1:9"))
    container = dataclasses.replace(
        config, runner=RunnerConfig("container", {"state_dir": env.tmp / "run-state"})
    )
    runner = container_runner(container)

    sweeper = retention_sweeper(container, runner)

    assert sweeper is not None
    assert (sweeper.sessions, sweeper.records) == (
        env.tmp / "run-state" / "sessions",
        env.tmp / "run-state" / "records",
    )
    assert sweeper.remove == runner.backend.remove
    assert retention_sweeper(config, env.runner) is None
    with pytest.raises(ConfigError, match="state_dir"):
        load_config(write_config(env, "http://127.0.0.1:9", extra='[retention]\nstate_dir = "x"\n'))


def _container_config(env: Env, prefix: str | None) -> Path:
    config = write_config(env, "http://127.0.0.1:9")
    runner = 'kind = "container"\nstate_dir = "run-state"\n'
    if prefix is not None:
        runner += f'prefix = "{prefix}"\n'
    text = config.read_text().replace('kind = "fake"\nscript = "script.yaml"\n', runner)
    config.write_text(text)
    return config


@pytest.mark.parametrize("prefix", ["KibitzQA", "kibitz_QA", "-kb", "kb.", "kb..qa", "kb/qa", ""])
def test_a_prefix_that_is_no_docker_image_name_is_refused_on_load(env: Env, prefix: str) -> None:
    with pytest.raises(ConfigError, match="runner: 'prefix'"):
        load_config(_container_config(env, prefix))


@pytest.mark.parametrize(("prefix", "expected"), [(None, "kibitz"), ("kb-qa.2_x", "kb-qa.2_x")])
def test_a_lowercase_prefix_loads(env: Env, prefix: str | None, expected: str) -> None:
    config = load_config(_container_config(env, prefix))

    assert runtime_config(config).prefix == expected
