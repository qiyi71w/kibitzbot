"""GitHub writes: the write-stage gate, the runtime override, 👀 on receipt, labels, reopen
(by a Maintainer, and by kibitzbot for the Reporter).

Each test drives the service from signed webhooks (and the ``kibitz`` CLI for the override)
with scripted phase outcomes, then asserts the requests fake GitHub received, the Drafts
and the issue state.
"""

from __future__ import annotations

import dataclasses
import itertools
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from conftest import (
    OPERATOR,
    REPORTER,
    SHADOW,
    TARGET,
    Env,
    shadow_after_the_labels,
    write_config,
)
from kibitzbot.cli import main
from kibitzbot.followup import format_comments
from kibitzbot.harness.agy import QuotaReading
from kibitzbot.issue import ChangeKind, Issue, IssueChange, IssueComment, Reopened
from kibitzbot.phases import Phase
from kibitzbot.profile import WriteStage
from kibitzbot.quota import RunType
from kibitzbot.quota_guard import decision as quota_decision
from kibitzbot.runtime.phase_runner import (
    ARGUMENT_LIMIT,
    COMMENTS_LIMIT,
    classification_prompt,
    follow_up_prompt,
)
from kibitzbot.store import Job, JobKind, JobStatus, ReviewDecision, Store
from kibitzbot.testing.fake_github import RecordedWrite
from kibitzbot.testing.fake_quota import FakeQuotaReader, quota_reading
from kibitzbot.testing.fake_runner import (
    classification_verdict,
    reproduction_verdict,
    succeeded,
)
from kibitzbot.testing.webhooks import issue_closed, issue_comment, issue_opened, issue_reopened
from kibitzbot.verdict import Primary, ReproductionOutcome

DUPLICATE = classification_verdict(
    primary=Primary.DUPLICATE, duplicate_of=12, needs_reproduction=False
)
ALL_OPS = ["reaction", "labels", "comment", "close"]


def op_of(write: RecordedWrite) -> str:
    if write.method == "PATCH":
        assert write.body is not None
        return "close" if write.body["state"] == "closed" else "reopen"
    endpoint = write.path.rsplit("/", 1)[-1]
    return {"reactions": "reaction", "labels": "labels", "comments": "comment"}[endpoint]


def executed(env: Env, number: int = 1) -> list[str]:
    """Kinds of the write requests that reached the target issue, in order."""
    prefix = f"/repos/{TARGET}/issues/{number}"
    return [op_of(w) for w in env.target_writes() if w.path.startswith(prefix)]


def drafted(env: Env, number: int = 1) -> list[str]:
    """Kinds of the operations the issue's latest Draft post lists as pending."""
    drafts = [d for d in env.drafts().values() if d["title"].endswith(f" issue {number}")]
    if not drafts:
        return []
    shadow_number = drafts[0]["number"]
    posts = [drafts[0]["body"]] + [
        c["body"] for c in env.github.comments_of("example/kibitzbot-shadow", shadow_number)
    ]
    words = {"Add reaction": "reaction", "Add labels": "labels", "Comment": "comment"}
    words |= {"Close": "close", "Reopen": "reopen"}
    ops = re.findall(
        r"^\d+\. ((?:Add|Remove|Comment|Close|Reopen) .+?):?$", posts[-1], re.MULTILINE
    )
    return [next(kind for word, kind in words.items() if op.startswith(word)) for op in ops]


def run(env: Env, *verdicts: object, number: int = 1, stage: str | None = None) -> None:
    if stage is not None:
        env.set_profile(stage=stage)
    env.start([(Phase.CLASSIFICATION, succeeded(v)) for v in verdicts])  # type: ignore[arg-type]
    env.open_issue(number)
    env.step()


def stage_cli(env: Env, stage: str, capsys: pytest.CaptureFixture[str]) -> str:
    config = write_config(env, "http://127.0.0.1:9")
    assert main(["--config", str(config), "project", "stage", TARGET, stage]) == 0
    return capsys.readouterr().out.strip()


@pytest.mark.parametrize(("stage", "done"), [("shadow", []), ("publish", ALL_OPS)])
def test_every_write_runs_in_publish_and_is_drafted_in_shadow(
    env: Env, stage: str, done: list[str]
) -> None:
    run(env, DUPLICATE, stage=stage)

    assert executed(env) == done
    assert drafted(env) == [op for op in ALL_OPS if op not in done]
    if not drafted(env):
        assert env.drafts() == {}
    issue = env.github.issues_of(TARGET)[1]
    if "close" in done:
        assert (issue["state"], issue["state_reason"]) == ("closed", "duplicate")
        assert env.github.labels_of(TARGET, 1) == ["duplicate"]
    else:
        assert issue["state"] == "open"
    assert env.state(TARGET, 1) == "closed-duplicate"


def test_eyes_is_added_when_the_event_arrives(env: Env) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))])
    env.open_issue(1)
    assert env.orchestrator is not None
    env.orchestrator.process_events()

    assert env.runner.calls == []
    assert env.github.reactions_of(TARGET, 1) == ["eyes"]

    env.step()
    assert executed(env) == ALL_OPS  # the run does not add it again


def test_eyes_in_shadow_mode_waits_in_the_draft(env: Env) -> None:
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))])
    env.open_issue(1)
    assert env.orchestrator is not None
    env.orchestrator.process_events()

    assert env.github.writes == []
    env.step()
    assert drafted(env)[0] == "reaction"


def test_lowered_override_applies_from_the_next_write_without_restart(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 3)
    env.open_issue(1)
    env.step()
    assert executed(env, 1) == ALL_OPS

    line = stage_cli(env, "shadow", capsys)
    assert line == f"{TARGET}: write stage shadow (profile publish, override shadow)"

    # Same service objects: no restart between the override and the next run.
    env.open_issue(2)
    env.step()
    assert executed(env, 2) == []
    assert drafted(env, 2) == ALL_OPS

    # Recovery is setting the override back to the profile's stage.
    line = stage_cli(env, "publish", capsys)
    assert line == f"{TARGET}: write stage publish (profile publish, override publish)"
    env.open_issue(3)
    env.step()
    assert executed(env, 3) == ALL_OPS


def test_override_above_the_profile_stage_keeps_the_profile_stage(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.set_profile(stage="shadow")
    line = stage_cli(env, "publish", capsys)
    assert line == f"{TARGET}: write stage shadow (profile shadow, override publish)"

    run(env, DUPLICATE)
    assert executed(env) == []
    assert drafted(env) == ALL_OPS

    config = write_config(env, "http://127.0.0.1:9")
    assert main(["--config", str(config), "status"]) == 0
    assert f"  {TARGET}: write stage shadow" in capsys.readouterr().out


def test_override_refuses_a_repository_without_profile(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(env, "http://127.0.0.1:9")
    assert main(["--config", str(config), "project", "stage", "example/other", "shadow"]) == 1
    assert "no usable profile" in capsys.readouterr().err


@pytest.mark.parametrize("stage", ["labels", "comments", "close-duplicates"])
def test_override_refuses_a_removed_stage(
    env: Env, capsys: pytest.CaptureFixture[str], stage: str
) -> None:
    env.set_profile(stage="publish")
    config = write_config(env, "http://127.0.0.1:9")
    with pytest.raises(SystemExit) as excinfo:
        main(["--config", str(config), "project", "stage", TARGET, stage])

    assert excinfo.value.code == 2
    # Python versions differ in whether argparse quotes the choices.
    assert re.search(r"choose from '?shadow'?, '?publish'?\)", capsys.readouterr().err)
    assert main(["--config", str(config), "status"]) == 0
    assert f"{TARGET}: write stage publish (profile publish, override none)" in (
        capsys.readouterr().out
    )


def test_overrides_at_removed_stages_are_dropped_when_the_database_opens(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    Store(env.db).close()
    old = {
        "example/kept": "shadow",
        "example/labels": "labels",
        "example/comments": "comments",
        "example/closes": "close-duplicates",
    }
    with closing(sqlite3.connect(env.db)) as conn:
        conn.executemany(
            "INSERT INTO stage_overrides VALUES (?, ?, '2026-12-01T12:00:00+00:00')", old.items()
        )
        conn.commit()

    for _ in range(2):  # every open upgrades; a second one finds nothing left to drop
        store = Store(env.db)
        assert {repo: store.stage_override(repo) for repo in old} == {
            "example/kept": WriteStage.SHADOW,
            "example/labels": None,
            "example/comments": None,
            "example/closes": None,
        }
        store.close()

    # An override saved afterwards survives the next open, and ``status`` reads it back.
    env.set_profile(stage="publish")
    config = write_config(env, "http://127.0.0.1:9")
    assert main(["--config", str(config), "project", "stage", TARGET, "publish"]) == 0
    capsys.readouterr()
    assert Store(env.db).stage_override(TARGET) is WriteStage.PUBLISH
    assert main(["--config", str(config), "status"]) == 0
    assert f"{TARGET}: write stage publish (profile publish, override publish)" in (
        capsys.readouterr().out
    )


def test_unmapped_classification_writes_no_label(env: Env) -> None:
    # The test profile maps ``proposal`` to no label.
    run(
        env,
        classification_verdict(primary=Primary.PROPOSAL, needs_reproduction=False),
        stage="publish",
    )

    assert executed(env) == ["reaction", "comment"]
    assert env.github.labels_of(TARGET, 1) == []


def test_needs_info_uses_its_mapped_label(env: Env) -> None:
    env.set_profile(stage="publish")
    needs_info = reproduction_verdict(outcome=ReproductionOutcome.NEEDS_INFO, missing_info=("OS",))
    env.start(
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(needs_info)),
        ]
    )
    env.open_issue(1)
    env.step()

    assert env.github.labels_of(TARGET, 1) == ["bug", "needs-info"]
    assert env.state(TARGET, 1) == "needs-info"


def test_label_deleted_after_the_profile_check_is_not_recreated(env: Env) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(classification_verdict(needs_reproduction=False)))])
    env.open_issue(1)
    assert env.orchestrator is not None
    env.orchestrator.process_events()  # the profile's labels are checked here
    env.github.repos[TARGET].labels.remove("bug")

    env.step()

    assert executed(env) == ["reaction", "comment"]
    assert "bug" not in env.github.repos[TARGET].labels


def test_reopened_issue_is_triaged_again_and_never_closed_again(env: Env) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 3)
    env.open_issue(1)
    env.step()
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"

    env.github.issues_of(TARGET)[1]["state"] = "open"
    env.github.add_comment(
        TARGET, 1, author="maint", body="Different stack trace.", association="MEMBER"
    )
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    # Triaged from scratch: a new Classification in a new session; the close is refused.
    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 2
    assert env.runner.calls[1].session_ref.conversation_id is None
    # The thread's human comments are part of the new Classification's input.
    assert [c.body for c in env.runner.calls[1].issue.comments] == ["Different stack trace."]
    # So is what kibitzbot took it for; no Reporter reply queued this reopen.
    assert env.runner.calls[1].issue.reopened == Reopened(12, 0)
    call = env.runner.calls[1]
    prompt = classification_prompt(call.ctx, call.issue, call.profile, "")
    assert "Earlier triage: kibitzbot classified this issue as a duplicate of #12" in prompt
    assert executed(env) == ["reaction", "labels", "comment", "close", "labels", "comment"]
    assert env.github.issues_of(TARGET)[1]["state"] == "open"
    assert env.state(TARGET, 1) == "reported"
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.no_close

    # The mark is permanent: a later run is refused the close as well.
    assert env.orchestrator is not None
    env.orchestrator.retry(TARGET, 1)
    env.step()
    assert executed(env).count("close") == 1
    assert env.github.issues_of(TARGET)[1]["state"] == "open"


def test_reopen_of_an_issue_kibitzbot_did_not_close_is_ignored(env: Env) -> None:
    # Shadow mode: the close was only drafted, so a reopen follows a human close.
    run(env, DUPLICATE)
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert len(env.runner.calls) == 1
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert not record.no_close


def test_stage_lowered_during_a_publish_drafts_the_remaining_writes(env: Env) -> None:
    env.set_profile(stage="publish")
    shadow_after_the_labels(env)
    run(env, DUPLICATE)

    assert executed(env) == ["reaction", "labels"]
    assert drafted(env) == ["comment", "close"]
    assert env.github.issues_of(TARGET)[1]["state"] == "open"
    [draft] = env.drafts().values()
    assert "### Executed writes" in draft["body"]


def test_stage_lowered_while_the_issue_labels_are_read_drafts_the_label_write(
    env: Env,
) -> None:
    env.set_profile(stage="publish")
    handle = env.github.handle

    def lower_while_reading_labels(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/repos/{TARGET}/issues/1/labels":
            env.store.set_stage_override(TARGET, WriteStage.SHADOW, env.clock())
        return handle(request)

    env.github.handle = lower_while_reading_labels  # type: ignore[method-assign]
    run(env, classification_verdict(needs_reproduction=False))

    assert executed(env) == ["reaction"]  # 👀 on receipt stays
    assert drafted(env) == ["labels", "comment"]


def test_text_a_lowered_stage_would_draft_is_scanned_before_any_write(env: Env) -> None:
    secret = "ghs_" + "FAKE" * 9
    env.set_profile(stage="publish")
    shadow_after_the_labels(env)
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))])
    env.open_issue(1, title=f"Crash with token {secret}")
    env.step()

    assert executed(env) == ["reaction"]  # 👀 on receipt, before the run
    assert env.drafts() == {}
    assert env.state(TARGET, 1) == "failed"
    [alert] = env.alerter.alerts
    assert "github-token in Draft" in alert.reason
    assert secret not in alert.reason


def test_reopen_not_yet_routed_stops_a_queued_rerun_from_closing_again(env: Env) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 2)
    env.open_issue(1)
    env.step()
    assert executed(env).count("close") == 1

    # An operator rerun is queued; the Maintainer's reopen is stored while the queue
    # runs, after this step's routing pass.
    assert env.orchestrator is not None
    env.orchestrator.retry(TARGET, 1)
    env.github.issues_of(TARGET)[1]["state"] = "open"
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.orchestrator.run_queue()

    assert executed(env).count("close") == 1
    assert env.github.issues_of(TARGET)[1]["state"] == "open"
    # Triaged again from scratch, in a new session, and marked never-close.
    assert env.runner.calls[-1].session_ref.conversation_id is None
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.no_close
    assert env.state(TARGET, 1) == "reported"


def test_issue_reopened_before_its_webhook_arrives_is_not_closed_again(env: Env) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 3)
    env.open_issue(1)
    env.step()

    # Reopened on GitHub; its webhook is not stored yet when the queued rerun runs.
    env.github.issues_of(TARGET)[1]["state"] = "open"
    assert env.orchestrator is not None
    env.orchestrator.retry(TARGET, 1)
    env.step()
    assert executed(env).count("close") == 1
    assert env.github.issues_of(TARGET)[1]["state"] == "open"
    assert env.state(TARGET, 1) == "reported"

    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()
    assert executed(env).count("close") == 1
    assert env.runner.calls[-1].session_ref.conversation_id is None
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.no_close


def test_earlier_judgement_names_the_issue_of_the_close_that_was_executed(env: Env) -> None:
    env.set_profile(stage="publish")
    rerun = classification_verdict(
        primary=Primary.DUPLICATE, duplicate_of=34, needs_reproduction=False
    )
    env.start(
        [
            (Phase.CLASSIFICATION, succeeded(DUPLICATE)),
            (Phase.CLASSIFICATION, succeeded(rerun)),
            (Phase.CLASSIFICATION, succeeded(DUPLICATE)),
        ]
    )
    env.open_issue(1)
    env.step()
    # Reopened on GitHub; a rerun before the webhook arrives names another issue, and its
    # close is refused.
    env.github.issues_of(TARGET)[1]["state"] = "open"
    assert env.orchestrator is not None
    env.orchestrator.retry(TARGET, 1)
    env.step()
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert executed(env).count("close") == 1
    assert env.runner.calls[-1].issue.reopened == Reopened(12, 0)


def test_earlier_judgement_is_left_out_when_it_would_not_fit_one_argument(env: Env) -> None:
    closed_by_kibitzbot(env)
    call = env.runner.calls[0]
    empty = dataclasses.replace(call.issue, body="")
    size = len(classification_prompt(call.ctx, empty, call.profile, "").encode())
    full = dataclasses.replace(
        call.issue, body="a" * (ARGUMENT_LIMIT - size - 10), reopened=Reopened(12, 0)
    )

    prompt = classification_prompt(call.ctx, full, call.profile, "")
    assert len(prompt.encode()) <= ARGUMENT_LIMIT
    assert "Earlier triage" not in prompt
    roomy = dataclasses.replace(full, body="short")
    assert "Earlier triage" in classification_prompt(call.ctx, roomy, call.profile, "")


def fail_once(
    env: Env, method: str, path: str, *, status: int = 502, lose_response: bool = False
) -> None:
    """Make the first ``method`` request to ``path`` fail: GitHub answers ``status``
    without applying it, or (``lose_response``) applies it and the response never arrives."""
    handle = env.github._handle
    pending = [True]

    def handle_or_fail(request: httpx.Request) -> httpx.Response:
        if pending and request.method == method and request.url.path == path:
            pending.clear()
            if not lose_response:
                return httpx.Response(status)
            handle(request)
            raise httpx.ReadTimeout("response lost", request=request)
        return handle(request)

    env.github._handle = handle_or_fail  # type: ignore[method-assign]


def test_reopen_routed_after_a_rerun_classified_triages_from_scratch(env: Env) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 3)
    env.open_issue(1)
    env.step()
    assert executed(env).count("close") == 1

    # Reopened on GitHub, its webhook late. An operator rerun classifies the issue, then
    # GitHub fails its comment and the job goes back to the queue.
    env.github.issues_of(TARGET)[1]["state"] = "open"
    fail_once(env, "POST", f"/repos/{TARGET}/issues/1/comments")
    assert env.orchestrator is not None
    env.orchestrator.retry(TARGET, 1)
    env.step()
    assert len(env.runner.calls) == 2
    assert len(env.store.jobs(JobStatus.QUEUED)) == 1

    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    # A new Classification in a new session, not the rerun's Verdict; the close is refused.
    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 3
    assert env.runner.calls[2].session_ref.conversation_id is None
    assert executed(env).count("close") == 1
    assert env.github.issues_of(TARGET)[1]["state"] == "open"
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.no_close
    assert env.state(TARGET, 1) == "reported"
    assert env.store.jobs(JobStatus.QUEUED) == []


def test_close_whose_response_was_lost_is_not_repeated_after_a_reopen(env: Env) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 2)
    fail_once(env, "PATCH", f"/repos/{TARGET}/issues/1", lose_response=True)
    env.open_issue(1)
    env.step()
    # GitHub closed the issue; kibitzbot never saw the answer and queued the job again.
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"
    assert len(env.store.jobs(JobStatus.QUEUED)) == 1

    env.github.issues_of(TARGET)[1]["state"] = "open"
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert executed(env).count("close") == 1
    assert env.github.issues_of(TARGET)[1]["state"] == "open"
    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 2
    assert env.runner.calls[1].session_ref.conversation_id is None
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.no_close
    assert env.state(TARGET, 1) == "reported"


@pytest.mark.parametrize(("noted_before_upgrade", "named"), [(False, 12), (True, 0)])
def test_earlier_judgement_names_the_issue_of_a_close_whose_response_was_lost(
    env: Env, noted_before_upgrade: bool, named: int
) -> None:
    env.set_profile(stage="publish")
    rerun = classification_verdict(
        primary=Primary.DUPLICATE, duplicate_of=34, needs_reproduction=False
    )
    env.start(
        [
            (Phase.CLASSIFICATION, succeeded(DUPLICATE)),
            (Phase.CLASSIFICATION, succeeded(rerun)),
            (Phase.CLASSIFICATION, succeeded(DUPLICATE)),
        ]
    )
    fail_once(env, "PATCH", f"/repos/{TARGET}/issues/1", lose_response=True)
    env.open_issue(1)
    env.step()
    if noted_before_upgrade:
        # The attempt of an older version names no job: which run closed is unknown.
        with closing(sqlite3.connect(env.db)) as conn:
            conn.execute("UPDATE close_attempts SET job_id = 0")
            conn.commit()
    env.step()  # the job queued again finds the issue closed and ends
    # Reopened on GitHub; a rerun before the webhook arrives names another issue.
    env.github.issues_of(TARGET)[1]["state"] = "open"
    assert env.orchestrator is not None
    env.orchestrator.retry(TARGET, 1)
    env.step()
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert [c.issue.reopened for c in env.runner.calls] == [None, None, Reopened(named, 0)]


def test_earlier_judgement_ignores_what_the_closing_job_classified_after_the_close(
    env: Env,
) -> None:
    env.set_profile(stage="publish")
    rerun = classification_verdict(
        primary=Primary.DUPLICATE, duplicate_of=34, needs_reproduction=False
    )
    env.start(
        [
            (Phase.CLASSIFICATION, succeeded(DUPLICATE)),
            (Phase.CLASSIFICATION, succeeded(rerun)),
            (Phase.CLASSIFICATION, succeeded(DUPLICATE)),
        ]
    )
    fail_once(env, "PATCH", f"/repos/{TARGET}/issues/1", lose_response=True)
    env.open_issue(1)
    env.step()
    # The job queued again was begun by a release that did not pin commits, so it starts
    # over; a Maintainer reopened the issue meanwhile and that webhook comes late.
    with closing(sqlite3.connect(env.db)) as conn:
        conn.execute("UPDATE jobs SET pinned_commit = NULL")
        conn.commit()
    env.github.issues_of(TARGET)[1]["state"] = "open"
    env.clock.advance(timedelta(minutes=5))
    env.step()
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert executed(env).count("close") == 1  # the rerun's close is refused
    assert [c.issue.reopened for c in env.runner.calls] == [None, None, Reopened(12, 0)]


def test_close_github_refused_leaves_later_closes_possible(env: Env) -> None:
    # A 4xx answer means GitHub did not close the issue: the next run may close it.
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 2)
    fail_once(env, "PATCH", f"/repos/{TARGET}/issues/1", status=403)
    env.open_issue(1)
    env.step()
    assert env.github.issues_of(TARGET)[1]["state"] == "open"

    env.step()  # the queued job resumes and closes the issue
    assert executed(env).count("close") == 1
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"


# Reopen for the Reporter ---------------------------------------------------------------


def reply(env: Env, *, comment_id: int = 70) -> None:
    """The Reporter comments on issue 1; the webhook carries the issue's state on GitHub."""
    state = env.github.issues_of(TARGET)[1]["state"]
    body = "It is not a duplicate: mine fails on load, not on save."
    env.deliver(
        "issue_comment",
        issue_comment(TARGET, 1, REPORTER, body, issue_state=state, comment_id=comment_id),
    )


def jobs_of(env: Env, kind: JobKind) -> list[Job]:
    return [job for status in JobStatus for job in env.store.jobs(status) if job.kind is kind]


def closed_by_kibitzbot(env: Env, runs: int = 1) -> None:
    """Issue 1 triaged as a duplicate in Publish mode and closed; ``runs`` Classifications
    are scripted in all."""
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * runs)
    env.open_issue(1)
    env.step()
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"


def no_close(env: Env) -> bool:
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    return record.no_close


def quota_at(env: Env, remaining: float, *, five_hour: float | None = None) -> QuotaReading:
    now = env.clock.now
    return quota_reading(
        remaining,
        remaining if five_hour is None else five_hour,
        weekly_reset=now + timedelta(days=7),
        five_hour_reset=now + timedelta(hours=5),
    )


def test_reporter_reply_reopens_the_issue_and_triages_it_again_once(env: Env) -> None:
    closed_by_kibitzbot(env, runs=3)

    reply(env)
    env.step()

    # The reopen job queued the triage itself: GitHub's webhook for the reopen never came.
    assert executed(env) == [*ALL_OPS, "reopen", "labels", "comment"]
    assert env.github.issues_of(TARGET)[1]["state"] == "open"
    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 2
    assert env.runner.calls[1].session_ref.conversation_id is None
    assert [job.result for job in jobs_of(env, JobKind.REOPEN)] == ["reopened: triage again"]
    assert len(jobs_of(env, JobKind.TRIAGE)) == 2
    assert no_close(env)
    assert env.state(TARGET, 1) == "reported"

    # That webhook, arriving late, is a bot event and starts nothing.
    env.deliver("issues", issue_reopened(TARGET, 1, "kibitzbot[bot]"))
    env.step()
    assert len(env.runner.calls) == 2

    # The issue is never closed again.
    assert env.orchestrator is not None
    env.orchestrator.retry(TARGET, 1)
    env.step()
    assert executed(env).count("close") == 1
    assert executed(env).count("reopen") == 1
    assert env.github.issues_of(TARGET)[1]["state"] == "open"


def test_triage_after_the_reopen_reads_the_reply_and_a_first_triage_the_body_only(
    env: Env,
) -> None:
    reply_text = "It is not a duplicate: mine fails on load, not on save."
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 2)
    env.github.add_issue(TARGET, 1, title="Parser fails", body="It fails.", author=REPORTER)
    env.github.add_comment(TARGET, 1, author="bystander", body="Same for me.")
    env.deliver("issues", issue_opened(TARGET, 1, REPORTER))
    env.step()
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"

    posted = env.github.add_comment(TARGET, 1, author=REPORTER, body=reply_text)
    reply(env, comment_id=posted["id"])
    env.step()

    first, again = env.runner.calls
    assert first.issue.comments == ()
    assert "Comments on the issue" not in classification_prompt(
        first.ctx, first.issue, first.profile, ""
    )
    # kibitzbot's own duplicate comment is left out; the Reporter's reply is in.
    assert [(c.author, c.body) for c in again.issue.comments] == [
        ("bystander", "Same for me."),
        (REPORTER, reply_text),
    ]
    assert again.issue.reopened == Reopened(12, posted["id"])
    prompt = classification_prompt(again.ctx, again.issue, again.profile, "")
    assert f"by {REPORTER} (NONE, Reporter)]\n{reply_text}" in prompt
    # The reply that led to the reopen comes first, before the older comment.
    section = comments_section(prompt)
    assert section.index(reply_text) < section.index("Same for me.")
    assert "Earlier triage: kibitzbot classified this issue as a duplicate of #12" in prompt
    assert "Earlier triage" not in classification_prompt(first.ctx, first.issue, first.profile, "")
    assert env.state(TARGET, 1) == "reported"


def comments_section(prompt: str) -> str:
    start = prompt.find("\n\n---\n\nComments on the issue")
    return prompt[start : prompt.index("\n\n---\n\nClosest matches")] if start >= 0 else ""


def test_reply_that_led_to_the_reopen_stays_in_when_later_comments_overflow(env: Env) -> None:
    closed_by_kibitzbot(env, runs=2)
    reply_text = "It is not a duplicate: mine fails on load, not on save."
    posted = env.github.add_comment(TARGET, 1, author=REPORTER, body=reply_text)
    reply(env, comment_id=posted["id"])
    # Before the triage runs, other people post long logs.
    for n in range(4):
        env.github.add_comment(TARGET, 1, author="bystander", body=f"log {n}\n" + "x" * 15_000)
    env.step()

    call = env.runner.calls[1]
    section = comments_section(classification_prompt(call.ctx, call.issue, call.profile, ""))
    assert len(section.encode()) <= COMMENTS_LIMIT
    assert reply_text in section
    # The newest logs whole, the next one cut, the oldest left out.
    assert "[1 comment(s) left out: too long]\n\n[comment id=" in section
    assert "log 3" in section
    assert "log 2" in section
    assert "log 1\nxxx" in section
    assert "x\n[the rest of this comment is left out: too long]" in section
    assert "log 0" not in section


def test_reply_that_queued_the_reopen_comes_before_later_long_comments(env: Env) -> None:
    closed_by_kibitzbot(env, runs=2)
    reply_text = "It is not a duplicate: mine fails on load, not on save."
    posted = env.github.add_comment(TARGET, 1, author=REPORTER, body=reply_text)
    reply(env, comment_id=posted["id"])
    env.github.add_comment(TARGET, 1, author=REPORTER, body="Full log:\n" + "r" * 40_000)
    env.github.add_comment(
        TARGET, 1, author="maint", body="Trace:\n" + "m" * 20_000, association="MEMBER"
    )
    env.step()

    call = env.runner.calls[1]
    section = comments_section(classification_prompt(call.ctx, call.issue, call.profile, ""))
    assert len(section.encode()) <= COMMENTS_LIMIT
    assert f"(NONE, Reporter)]\n{reply_text}\n\n" in section
    assert "[the rest of this comment is left out: too long]" in section


def test_comments_never_push_the_prompt_past_one_command_line_argument(env: Env) -> None:
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))] * 2)
    body = "解析" * 18_000  # 108,000 bytes: the first triage's prompt fits
    env.github.add_issue(TARGET, 1, title="Parser fails", body=body, author=REPORTER)
    env.deliver("issues", issue_opened(TARGET, 1, REPORTER, body=body))
    env.step()
    posted = env.github.add_comment(
        TARGET, 1, author=REPORTER, body="Not a duplicate. " + "y" * 30_000
    )
    reply(env, comment_id=posted["id"])
    env.step()

    first, again = (classification_prompt(c.ctx, c.issue, c.profile, "") for c in env.runner.calls)
    assert comments_section(first) == ""
    assert len(again.encode()) <= ARGUMENT_LIMIT
    assert "Not a duplicate. yyy" in again
    assert again.endswith(first[first.index("\n\n---\n\nClosest matches") :])
    assert "y\n[the rest of this comment is left out: too long]" in again


def test_longest_body_is_cut_to_one_command_line_argument(env: Env) -> None:
    closed_by_kibitzbot(env)
    call = env.runner.calls[0]
    short = classification_prompt(call.ctx, call.issue, call.profile, "")
    body = "解" * 65_536  # GitHub's longest body, 196,608 bytes

    for reopened in (None, Reopened(12, 0)):
        issue = dataclasses.replace(call.issue, body=body, reopened=reopened)
        prompt = classification_prompt(call.ctx, issue, call.profile, "")
        assert len(prompt.encode()) <= ARGUMENT_LIMIT
        tail = short[short.index("\n\n---\n\nClosest matches") :]
        assert prompt.endswith("解\n[the rest of the body is left out: too long]" + tail)
        assert "Earlier triage" not in prompt


def test_body_cut_stays_within_the_argument_when_project_notes_leave_little_room(
    env: Env,
) -> None:
    closed_by_kibitzbot(env)
    call = env.runner.calls[0]
    mark = "\n[the rest of the body is left out: too long]"

    def prompt(hints: str, body: str) -> str:
        profile = dataclasses.replace(call.profile, build_hints=hints)
        return classification_prompt(
            call.ctx, dataclasses.replace(call.issue, body=body), profile, ""
        )

    one = len(prompt("x", "").encode())
    for room in (0, 1, len(mark) - 1, len(mark), len(mark) + 3):
        hints = "x" * (1 + ARGUMENT_LIMIT - one - room)  # leaves ``room`` for the body
        cut = prompt(hints, "解" * 65_536)
        assert len(cut.encode()) <= ARGUMENT_LIMIT
        assert (mark in cut) == (room >= len(mark))


def test_long_follow_up_batch_is_cut_to_one_command_line_argument(env: Env) -> None:
    closed_by_kibitzbot(env)
    call = env.runner.calls[0]
    people = (("bystander", "NONE"), (REPORTER, "NONE"), ("bystander", "NONE"), ("maint", "MEMBER"))
    changes = tuple(
        IssueChange(ChangeKind.COMMENT, who, association, f"log {n}\n" + "日" * 15_000, 100 + n)
        for n, (who, association) in enumerate(people)
    )
    issue = dataclasses.replace(call.issue, changes=changes)

    prompt = follow_up_prompt(call.ctx, issue, call.profile, "")
    assert len(prompt.encode()) <= ARGUMENT_LIMIT
    # The Maintainer's and the Reporter's whole, the newer bystander's cut, the oldest left out.
    assert "[1 change(s) left out: too long]\n\n[new comment id=101" in prompt
    for n in (1, 3):
        assert f"log {n}\n{'日' * 15_000}\n" in prompt
    assert "日\n[the rest of this change is left out: too long]\n\n[new comment id=103" in prompt
    assert "log 0" not in prompt
    assert prompt.index("log 1") < prompt.index("log 2") < prompt.index("log 3")

    small = dataclasses.replace(issue, changes=(dataclasses.replace(changes[1], body="Fails."),))
    prompt = follow_up_prompt(call.ctx, small, call.profile, "")
    assert f"\n[new comment id=101 by {REPORTER} (NONE, Reporter)]\nFails.\n" in prompt
    assert "left out" not in prompt


def test_comments_fit_the_limit_exactly_or_the_first_kept_one_is_cut() -> None:
    at = datetime(2026, 12, 1, tzinfo=UTC)
    older = IssueComment(1, "someone", "NONE", "older", at)
    reply_comment = IssueComment(2, REPORTER, "NONE", "é" * 600, at)
    issue = Issue(1, "t", "b", REPORTER, at, comments=(older, reply_comment))

    whole = format_comments(issue, 10_000)
    assert format_comments(issue, len(whole.encode())) == whole
    assert "left out" not in whole

    cut = format_comments(issue, 1000)
    assert len(cut.encode()) <= 1000
    assert cut.startswith("[1 comment(s) left out: too long]\n\n[comment id=2 by ")
    assert cut.endswith("é\n[the rest of this comment is left out: too long]")
    assert format_comments(issue, 10) == ""


CUT_MARK = "\n[the rest of this comment is left out: too long]"


@pytest.mark.parametrize("trigger", [None, 10, 13])
def test_comments_keep_their_rules_at_every_size(trigger: int | None) -> None:
    at = datetime(2026, 12, 1, tzinfo=UTC)
    bodies = ("Fails on load.", "解析失败，" + "字" * 40, "x" * 300, "Looking.")
    people = ((REPORTER, "NONE"), ("maint", "MEMBER"), ("bystander", "NONE"), (REPORTER, "NONE"))
    for order in itertools.permutations(bodies):
        comments = tuple(
            IssueComment(10 + k, people[k][0], people[k][1], body, at)
            for k, body in enumerate(order)
        )
        reopened = Reopened(12, trigger) if trigger else None
        issue = Issue(1, "t", "b", REPORTER, at, comments=comments, reopened=reopened)
        full = format_comments(issue, 10**6)
        parts = {int(p[12:14]): p for p in full.split("\n\n")}
        # Importance: the reply that queued the reopen, then the Reporter's and Maintainers'
        # (all but the bystander's, id 12), newer first.
        ranked = sorted(parts, key=lambda c: (c != trigger, c == 12, -c))
        for limit in range(len(full.encode()) + 2):
            out = format_comments(issue, limit)
            assert len(out.encode()) <= limit
            note = re.match(r"\[(\d+) comment\(s\) left out: too long\]\n\n", out)
            shown = out[note.end() :] if note else out
            segments = re.split(r"\n\n(?=\[comment id=)", shown) if shown else []
            whole = [c for c in ranked if parts[c] in segments]
            cut = [s for s in segments if s not in parts.values()]
            kept = ranked[: len(whole) + len(cut)]
            assert whole == ranked[: len(whole)]
            assert len(cut) <= 1
            if cut:
                assert cut[0].endswith(CUT_MARK)
                heading_line = parts[kept[-1]].split("\n", 1)[0] + "\n"
                assert cut[0].startswith(heading_line)
                assert len(cut[0]) > len(heading_line + CUT_MARK)
                assert parts[kept[-1]].startswith(cut[0][: -len(CUT_MARK)])
            seen = [kept[-1] if s in cut else int(s[12:14]) for s in segments]
            assert seen == sorted(kept, key=lambda c: (c != trigger, c))
            left = len(parts) - len(kept)
            if note:
                assert int(note.group(1)) == left > 0
            elif left and kept:  # the note goes only for want of room
                missing = f"[{left} comment(s) left out: too long]\n\n"
                assert len(out.encode()) + len(missing.encode()) > limit
            if len(full.encode()) <= limit:
                assert out == full
            if trigger and len(parts[trigger].encode()) <= limit:
                assert seen[0] == trigger
                assert segments[0] == parts[trigger]
            elif trigger:  # a cut of it, once its heading, a first character and the mark fit
                smallest = parts[trigger][: parts[trigger].index("\n") + 2] + CUT_MARK
                if limit >= len(smallest.encode()):
                    assert seen[0] == trigger


def test_reply_that_led_to_the_reopen_stays_whole_wherever_it_fits_the_argument(
    env: Env,
) -> None:
    closed_by_kibitzbot(env, runs=2)
    env.github.add_comment(TARGET, 1, author="bystander", body="Same for me.")
    posted = env.github.add_comment(TARGET, 1, author=REPORTER, body="Fails on load.")
    reply(env, comment_id=posted["id"])
    env.step()
    call = env.runner.calls[1]
    assert call.issue.reopened == Reopened(12, posted["id"])

    def prompt(issue: Issue, body: str) -> str:
        return classification_prompt(
            call.ctx, dataclasses.replace(issue, body=body), call.profile, ""
        )

    bare = dataclasses.replace(call.issue, comments=(), reopened=None)
    whole = prompt(call.issue, "")
    start = whole.index("\n\n---\n\nComments on the issue")
    judgement = whole[whole.index("\n\n---\n\nEarlier triage") : start]
    heading = whole[start : whole.index("[", start)]
    reply_part = f"[comment id={posted['id']} by {REPORTER} (NONE, Reporter)]\nFails on load."
    needed = len((judgement + heading + reply_part).encode())
    base = len(prompt(bare, "").encode())
    # The room the body leaves, a byte at a time across where the reply stops fitting.
    for room in range(needed - 150, needed + 150):
        again = prompt(call.issue, "a" * (ARGUMENT_LIMIT - base - room))
        assert len(again.encode()) <= ARGUMENT_LIMIT
        assert ("Earlier triage" in again) == (room >= len(judgement.encode()))
        if room >= needed:
            section = comments_section(again)[len(heading) :]
            section = re.sub(r"^\[\d+ comment\(s\) left out: too long\]\n\n", "", section)
            assert section.startswith(reply_part)


def test_reopen_in_shadow_mode_is_only_drafted_and_approving_it_executes_nothing(
    env: Env,
) -> None:
    closed_by_kibitzbot(env)
    env.store.set_stage_override(TARGET, WriteStage.SHADOW, env.clock())

    reply(env)
    env.step()

    assert drafted(env) == ["reopen"]
    assert executed(env) == ALL_OPS
    assert [job.result for job in jobs_of(env, JobKind.REOPEN)] == ["reopen drafted"]
    assert env.state(TARGET, 1) == "closed-duplicate"

    [draft] = env.drafts().values()
    approval = issue_comment(
        SHADOW, draft["number"], OPERATOR, "可以", association="OWNER", comment_id=80
    )
    env.deliver("issue_comment", approval)
    env.step()

    assert env.store.drafts()[0].review is ReviewDecision.APPROVE
    assert executed(env) == ALL_OPS
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"
    assert not no_close(env)
    assert len(env.runner.calls) == 1


def test_reopen_carried_out_later_pins_its_own_reply_not_a_drafted_one(env: Env) -> None:
    closed_by_kibitzbot(env, runs=2)
    env.store.set_stage_override(TARGET, WriteStage.SHADOW, env.clock())
    drafted_reply = env.github.add_comment(TARGET, 1, author=REPORTER, body="A " * 20_000)
    reply(env, comment_id=drafted_reply["id"])
    env.step()
    assert [job.result for job in jobs_of(env, JobKind.REOPEN)] == ["reopen drafted"]

    env.store.set_stage_override(TARGET, WriteStage.PUBLISH, env.clock())
    real_reply = env.github.add_comment(TARGET, 1, author=REPORTER, body="Not a duplicate.")
    reply(env, comment_id=real_reply["id"])
    env.step()

    call = env.runner.calls[-1]
    assert call.issue.reopened == Reopened(12, real_reply["id"])
    section = comments_section(classification_prompt(call.ctx, call.issue, call.profile, ""))
    assert "(NONE, Reporter)]\nNot a duplicate." in section


def test_reporter_reply_after_a_human_carried_out_a_drafted_close_is_ignored(env: Env) -> None:
    run(env, DUPLICATE)  # Shadow mode: the close is only drafted
    env.github.issues_of(TARGET)[1]["state"] = "closed"
    env.deliver("issues", issue_closed(TARGET, 1, "maint"))

    reply(env)
    env.step()

    assert jobs_of(env, JobKind.REOPEN) == []
    assert "reopen" not in drafted(env)
    assert env.target_writes() == []
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"


def test_reopen_whose_answer_was_lost_still_pins_the_reply(env: Env) -> None:
    closed_by_kibitzbot(env, runs=2)
    reply_text = "It is not a duplicate: mine fails on load, not on save."
    posted = env.github.add_comment(TARGET, 1, author=REPORTER, body=reply_text)
    fail_once(env, "PATCH", f"/repos/{TARGET}/issues/1", lose_response=True)
    reply(env, comment_id=posted["id"])
    env.step()
    # GitHub reopened the issue; kibitzbot never saw the answer and queued the job again.
    assert env.github.issues_of(TARGET)[1]["state"] == "open"
    assert len(env.runner.calls) == 1
    env.github.add_comment(TARGET, 1, author=REPORTER, body="Full log:\n" + "r" * 40_000)
    env.step()

    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 2
    call = env.runner.calls[1]
    assert call.issue.reopened == Reopened(12, posted["id"])
    section = comments_section(classification_prompt(call.ctx, call.issue, call.profile, ""))
    assert f"(NONE, Reporter)]\n{reply_text}\n\n" in section
    assert env.github.issues_of(TARGET)[1]["state"] == "open"


def test_reopen_github_did_not_apply_pins_no_reply_when_a_maintainer_reopened(
    env: Env,
) -> None:
    closed_by_kibitzbot(env, runs=2)
    fail_once(env, "PATCH", f"/repos/{TARGET}/issues/1", status=502)
    reply(env)
    env.step()
    # The reopen failed and the job went back to the queue; a Maintainer reopens the issue
    # before it runs again, and that webhook comes late.
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"
    env.github.issues_of(TARGET)[1]["state"] = "open"
    env.step()
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 2
    assert env.runner.calls[1].issue.reopened == Reopened(12, 0)


def test_issue_a_maintainer_reopens_while_the_reopen_is_sent_keeps_the_comment_order(
    env: Env,
) -> None:
    closed_by_kibitzbot(env, runs=2)
    env.github.add_comment(TARGET, 1, author="maint", body="Looking.", association="MEMBER")
    reply_text = "It is not a duplicate: mine fails on load, not on save."
    posted = env.github.add_comment(TARGET, 1, author=REPORTER, body=reply_text)
    handle = env.github._handle

    def maintainer_first(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH" and request.url.path == f"/repos/{TARGET}/issues/1":
            # The Maintainer reopens the issue after the job read it as closed.
            env.github.issues_of(TARGET)[1]["state"] = "open"
        return handle(request)

    env.github._handle = maintainer_first  # type: ignore[method-assign]
    reply(env, comment_id=posted["id"])
    env.step()
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 2
    call = env.runner.calls[1]
    assert call.issue.reopened == Reopened(12, 0)
    section = comments_section(classification_prompt(call.ctx, call.issue, call.profile, ""))
    assert section.index("Looking.") < section.index(reply_text)


def test_issue_reopened_before_the_reopen_job_runs_is_triaged_again_once(env: Env) -> None:
    closed_by_kibitzbot(env, runs=2)

    # A Maintainer reopens the issue after the Reporter's reply; that webhook comes late.
    reply(env)
    env.github.issues_of(TARGET)[1]["state"] = "open"
    env.step()
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert executed(env).count("reopen") == 0
    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 2
    assert env.runner.calls[1].session_ref.conversation_id is None
    assert no_close(env)
    assert env.state(TARGET, 1) == "reported"
    # The Maintainer, not kibitzbot, reopened it: no reply is pinned.
    assert env.runner.calls[1].issue.reopened == Reopened(12, 0)


def test_reopen_runs_below_the_quota_reserve(env: Env) -> None:
    reader = FakeQuotaReader(quota_at(env, 0.95))
    env.quota = reader
    closed_by_kibitzbot(env, runs=2)

    reader.reading = quota_at(env, 0.10)
    env.clock.advance(timedelta(minutes=1))
    reply(env)
    env.step()

    # A gated run would be held now; the queue itself is not paused.
    assert env.store.pause() is None
    latest = env.store.latest_quota_reading()
    gate = quota_decision(env.store, RunType.THIRD_PARTY_FOLLOW_UP, latest, env.clock())
    assert not gate.allowed
    assert executed(env).count("reopen") == 1
    assert env.state(TARGET, 1) == "reported"


def test_reopen_waits_while_the_queue_is_paused(env: Env) -> None:
    reader = FakeQuotaReader(quota_at(env, 0.95))
    env.quota = reader
    closed_by_kibitzbot(env, runs=2)

    # The 5-hour pool runs out: the queue pauses until its reset.
    reader.reading = quota_at(env, 0.95, five_hour=0.0)
    env.clock.advance(timedelta(minutes=1))
    reply(env)
    env.step()

    assert env.store.pause() is not None
    assert executed(env).count("reopen") == 0
    assert [job.status for job in jobs_of(env, JobKind.REOPEN)] == [JobStatus.QUEUED]

    env.clock.advance(timedelta(hours=5))
    reader.reading = quota_at(env, 0.95)
    env.step()

    assert env.store.pause() is None
    assert executed(env).count("reopen") == 1
    assert env.state(TARGET, 1) == "reported"


def test_reporter_reply_does_not_reopen_an_issue_a_person_closed(env: Env) -> None:
    # GitHub fails kibitzbot's close without applying it. The outcome stays unknown to
    # kibitzbot, which counts the issue as closed by it and so never closes it again.
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(DUPLICATE))])
    fail_once(env, "PATCH", f"/repos/{TARGET}/issues/1")
    env.open_issue(1)
    env.step()
    env.step()
    assert env.github.issues_of(TARGET)[1]["state"] == "open"

    # A Maintainer closes it; then the Reporter replies.
    issue = env.github.issues_of(TARGET)[1]
    issue.update(state="closed", closed_by={"login": "maint", "type": "User"})
    env.deliver("issues", issue_closed(TARGET, 1, "maint"))
    reply(env)
    env.step()

    assert executed(env).count("reopen") == 0
    assert "reopen" not in drafted(env)
    assert env.github.issues_of(TARGET)[1]["state"] == "closed"
    assert not no_close(env)
