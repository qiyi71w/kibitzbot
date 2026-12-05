"""Issue state machine branches, phase failures, re-queueing, crash recovery and the queue.

Each test drives the service from a signed webhook (or ``retry``), replays scripted phase
outcomes and asserts the resulting issue state, Drafts and GitHub writes.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import DESKTOP, SHADOW, TARGET, Env, shadow_after_the_labels
from kibitzbot.context import RunContext
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import ProjectProfile
from kibitzbot.runner import PhaseOutcome, SessionRef
from kibitzbot.store import JobKind, JobStatus, Lane, Store
from kibitzbot.testing.fake_quota import FakeQuotaReader, quota_reading
from kibitzbot.testing.fake_runner import (
    FAKE_CONVERSATION_ID,
    FakePhaseRunner,
    audit_failed,
    classification_verdict,
    failed,
    reproduction_verdict,
    succeeded,
)
from kibitzbot.testing.repos import commit_files, make_bare_repo
from kibitzbot.testing.webhooks import issue_reopened
from kibitzbot.verdict import Primary, ReproductionOutcome

NEEDS_REPRO = classification_verdict()
NO_REPRO = classification_verdict(needs_reproduction=False)


def pending_writes(body: str) -> dict[str, Any]:
    """The rendered comment and the list of operations a Draft post proposes."""
    ops = re.findall(r"^\d+\. ((?:Add|Remove|Comment|Close) .+?):?$", body, re.MULTILINE)
    comment = re.search(r"report:\n\n(`{3,})markdown\n(.*?)\n\1$", body, re.DOTALL | re.MULTILINE)
    return {"ops": ops, "comment": comment.group(2) if comment else None}


def draft_body(env: Env, number: int = 1) -> str:
    return env.drafts()[number]["body"]


def run_issue(env: Env, script: list, *, repo: str = TARGET, number: int = 1) -> None:
    env.start(script)
    env.open_issue(number, repo=repo)
    env.step()


def assert_no_target_writes(env: Env) -> None:
    assert env.target_writes() == []


def test_no_reproduction_needed_reports(env: Env) -> None:
    run_issue(env, [(Phase.CLASSIFICATION, succeeded(NO_REPRO))])

    assert env.state(TARGET, 1) == "reported"
    writes = pending_writes(draft_body(env))
    assert writes["ops"] == [
        "Add reaction `eyes` to the issue",
        "Add labels `bug`",
        "Comment with the `classification` report",
    ]
    assert "**Classification:** `bug`" in writes["comment"]
    assert_no_target_writes(env)


def test_duplicate_is_closed_with_a_pointer(env: Env) -> None:
    verdict = classification_verdict(
        primary=Primary.DUPLICATE, duplicate_of=12, fixed_in="#40", needs_reproduction=False
    )
    run_issue(env, [(Phase.CLASSIFICATION, succeeded(verdict))])

    assert env.state(TARGET, 1) == "closed-duplicate"
    writes = pending_writes(draft_body(env))
    assert writes["ops"][1:] == [
        "Add labels `duplicate`",
        "Comment with the `duplicate` report",
        "Close the issue as `duplicate`",
    ]
    assert "**Duplicate of:** #12" in writes["comment"]
    assert "**Fixed in:** #40" in writes["comment"]
    assert_no_target_writes(env)


def test_reproduction_continues_the_conversation_and_reports(env: Env) -> None:
    run_issue(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)),
            (Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED)),
        ],
    )

    assert env.state(TARGET, 1) == "reported"
    assert env.runner.calls[1].session_ref.conversation_id == FAKE_CONVERSATION_ID
    comment = pending_writes(draft_body(env))["comment"]
    assert "**Reproduction:** reproduced" in comment
    assert "$ python -m pytest tests/test_parser.py" in comment
    assert "### Verdicts" in draft_body(env)
    assert "#### reproduction (audit: passed)" in draft_body(env)


def test_failed_reproduction_audit_still_reports_not_reproduced(env: Env) -> None:
    run_issue(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)),
            (Phase.REPRODUCTION, audit_failed(reproduction_verdict())),
        ],
    )

    assert env.state(TARGET, 1) == "reported"
    comment = pending_writes(draft_body(env))["comment"]
    assert "**Reproduction:** not reproduced" in comment
    assert "did not confirm" in comment
    assert "$ python -m pytest" not in comment
    # Nothing of the agent's own account of the reproduction is published unconfirmed;
    # the Classification's explanation stays.
    assert "The parser raises on the reporter's input." not in comment
    assert "I reproduced" not in comment
    assert "Thanks for the report" in comment
    # The reviewer still sees the Verdict and that its audit failed.
    assert "#### reproduction (audit: failed)" in draft_body(env)
    assert "I reproduced the error" in draft_body(env)
    runs = env.store.runs_for(TARGET, 1)
    assert [r.audit for r in runs] == [AuditStatus.NOT_APPLICABLE, AuditStatus.FAILED]


def test_reproduction_missing_information_needs_info(env: Env) -> None:
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.NEEDS_INFO, missing_info=("OS version", "sample file")
    )
    run_issue(
        env,
        [(Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)), (Phase.REPRODUCTION, succeeded(verdict))],
    )

    assert env.state(TARGET, 1) == "needs-info"
    writes = pending_writes(draft_body(env))
    assert writes["ops"][1] == "Add labels `bug`, `needs-info`"
    assert "- OS version\n- sample file" in writes["comment"]


def test_agent_judged_other_platform_reports_platform_unavailable(env: Env) -> None:
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.PLATFORM_UNAVAILABLE,
        required_platform="windows",
        static_findings="The path handling only differs on Windows.",
    )
    run_issue(
        env,
        [(Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)), (Phase.REPRODUCTION, succeeded(verdict))],
    )

    assert env.state(TARGET, 1) == "reported"
    comment = pending_writes(draft_body(env))["comment"]
    assert "not possible on the available platforms" in comment
    assert "**Required platform:** `windows`" in comment
    assert "The path handling only differs on Windows." in comment


def test_no_executable_platform_reports_from_audited_static_evidence(env: Env) -> None:
    verdict = classification_verdict(static_findings="Checked the registry key lookup.")
    run_issue(
        env,
        [(Phase.CLASSIFICATION, succeeded(verdict, audit=AuditStatus.PASSED))],
        repo=DESKTOP,
    )

    assert env.state(DESKTOP, 1) == "reported"
    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION]
    comment = pending_writes(draft_body(env))["comment"]
    assert "not possible on the available platforms" in comment
    assert "**Required platform:** `windows`, `macos`" in comment
    assert "Checked the registry key lookup." in comment
    assert "**Code references:** `src/parser.py:parse`" in comment


def test_no_executable_platform_with_failed_audit_fails_without_writes(env: Env) -> None:
    verdict = classification_verdict(static_findings="Made-up evidence.")
    unaudited = PhaseOutcome(succeeded(verdict).result, AuditStatus.FAILED, None, None)
    run_issue(env, [(Phase.CLASSIFICATION, unaudited)], repo=DESKTOP)

    record = env.store.get_issue(DESKTOP, 1)
    assert record is not None
    assert record.state.value == "failed"
    assert "static evidence audit" in (record.last_error or "")
    assert env.drafts() == {}
    assert env.github.writes == []

    # retry runs the issue again.
    env.start([(Phase.CLASSIFICATION, succeeded(verdict, audit=AuditStatus.PASSED))])
    env.orchestrator.retry(DESKTOP, 1)
    env.step()
    assert env.state(DESKTOP, 1) == "reported"


FAILING_KINDS = [
    ErrorKind.TIMEOUT,
    ErrorKind.SCHEMA_INVALID,
    ErrorKind.SOFT_DENIED,
    ErrorKind.HARNESS_ERROR,
    ErrorKind.RUNTIME_ERROR,
]


@pytest.mark.parametrize("error_kind", FAILING_KINDS)
def test_failed_classification_fails_the_issue_without_writes(
    env: Env, error_kind: ErrorKind
) -> None:
    run_issue(env, [(Phase.CLASSIFICATION, failed(error_kind))])

    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.state.value == "failed"
    assert record.last_error == f"classification: {error_kind.value}"
    assert env.github.writes == []
    assert env.store.jobs(JobStatus.QUEUED) == []


@pytest.mark.parametrize("error_kind", FAILING_KINDS)
def test_failed_reproduction_discards_the_classification_writes(
    env: Env, error_kind: ErrorKind
) -> None:
    run_issue(
        env,
        [(Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)), (Phase.REPRODUCTION, failed(error_kind))],
    )

    assert env.state(TARGET, 1) == "failed"
    assert env.github.writes == []
    assert env.store.writes_for(TARGET, 1) == []


def test_verdict_failing_the_schema_is_a_failure(env: Env) -> None:
    # A Reproduction Verdict where the Classification Verdict belongs.
    run_issue(env, [(Phase.CLASSIFICATION, succeeded(reproduction_verdict()))])

    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert (record.state.value, record.last_error) == (
        "failed",
        "classification: schema_invalid",
    )
    assert env.github.writes == []


@pytest.mark.parametrize(
    "verdict",
    [
        reproduction_verdict(outcome=ReproductionOutcome.NEEDS_INFO, missing_info=()),
        reproduction_verdict(
            outcome=ReproductionOutcome.PLATFORM_UNAVAILABLE,
            required_platform="",
            static_findings="Only the Windows code path differs.",
        ),
    ],
    ids=["needs-info-without-missing-info", "platform-unavailable-without-platform"],
)
def test_reproduction_outcome_without_its_fields_fails_without_writes(
    env: Env, verdict: Any
) -> None:
    run_issue(
        env,
        [(Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)), (Phase.REPRODUCTION, succeeded(verdict))],
    )

    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert (record.state.value, record.last_error) == ("failed", "reproduction: schema_invalid")
    assert env.github.writes == []
    assert env.drafts() == {}


@pytest.mark.parametrize("error_kind", [ErrorKind.AUTH_FAILED, ErrorKind.QUOTA_EXHAUSTED])
def test_auth_and_quota_failures_requeue_and_keep_the_session(
    env: Env, error_kind: ErrorKind
) -> None:
    run_issue(
        env,
        [(Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)), (Phase.REPRODUCTION, failed(error_kind))],
    )

    assert env.state(TARGET, 1) == "queued"
    [job] = env.store.jobs(JobStatus.QUEUED)
    assert job.result == f"reproduction: {error_kind.value}"
    assert env.github.writes == []

    # Later (same process or after a restart) the run resumes at Reproduction.
    env.start([(Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED))])
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert [c.phase for c in env.runner.calls] == [Phase.REPRODUCTION]
    assert env.runner.calls[0].session_ref.conversation_id == FAKE_CONVERSATION_ID
    assert len(env.drafts()) == 1


class ProcessDied(BaseException):
    """Stands in for the service process being killed mid-run."""

    @classmethod
    def raise_(cls, *args: object, **kwargs: object) -> None:
        raise cls


class DyingRunner:
    def __init__(self, inner: FakePhaseRunner) -> None:
        self._inner = inner

    def run(
        self,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        session_ref: SessionRef,
    ) -> PhaseOutcome:
        if phase is Phase.REPRODUCTION:
            raise ProcessDied
        return self._inner.run(ctx, issue, phase, profile, session_ref)


def test_restart_resumes_the_interrupted_run_with_its_conversation(env: Env) -> None:
    env.start(runner=DyingRunner(FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NEEDS_REPRO))])))
    env.open_issue(1)
    with pytest.raises(ProcessDied):
        env.step()
    assert env.state(TARGET, 1) == "reproducing"

    orchestrator = env.start(
        [(Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED))]
    )
    assert orchestrator.recover() == 1
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert [c.phase for c in env.runner.calls] == [Phase.REPRODUCTION]
    assert env.runner.calls[0].session_ref.conversation_id == FAKE_CONVERSATION_ID
    assert "#### classification" in draft_body(env)


def test_later_runs_append_to_the_same_draft(env: Env) -> None:
    run_issue(env, [(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.orchestrator.retry(TARGET, 1)
    env.step()

    assert list(env.drafts()) == [1]
    [comment] = env.github.comments_of(SHADOW, 1)
    assert "Comment with the `classification` report" in comment["body"]
    assert env.store.drafts()[0].posts == 2


class SerialCheckingRunner:
    """Records phase calls and checks no other job can start while one runs."""

    def __init__(self, env: Env, script: list) -> None:
        self._env = env
        self._inner = FakePhaseRunner(script)
        self.issues: list[int] = []

    def run(
        self,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        session_ref: SessionRef,
    ) -> PhaseOutcome:
        assert self._env.store.claim() is None
        self.issues.append(issue.number)
        return self._inner.run(ctx, issue, phase, profile, session_ref)


def test_runs_are_serial_and_live_jobs_go_before_replay(env: Env) -> None:
    # Plenty of quota, so the Quota reserve lets the Replay job run too.
    env.quota = FakeQuotaReader(
        quota_reading(
            1.0,
            1.0,
            weekly_reset=env.clock.now + timedelta(days=1),
            five_hour_reset=env.clock.now + timedelta(hours=1),
        )
    )
    runner = SerialCheckingRunner(env, [(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 3)
    env.start(runner=runner)
    for number in (1, 2, 3):
        env.github.add_issue(TARGET, number, title="t", body="b", author=f"user{number}")
    now = datetime.now(UTC)
    env.store.enqueue(Lane.REPLAY, JobKind.TRIAGE, TARGET, 1, "replay", now)
    env.store.enqueue(Lane.LIVE, JobKind.TRIAGE, TARGET, 2, "live", now)
    env.store.enqueue(Lane.LIVE, JobKind.TRIAGE, TARGET, 3, "live", now)

    env.step()

    assert runner.issues == [2, 3, 1]
    assert env.store.jobs(JobStatus.QUEUED) == []


def test_issue_closed_before_its_run_is_not_triaged(env: Env) -> None:
    env.start([])
    env.open_issue(1)
    env.github.issues_of(TARGET)[1]["state"] = "closed"
    env.step()

    assert env.runner.calls == []
    assert env.github.writes == []
    assert env.state(TARGET, 1) == "skipped"
    assert env.drafts() == {}


def test_draft_opened_just_before_a_crash_is_the_one_later_runs_append_to(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The shadow repository accepted the new Draft issue; the process died before the
    # database recorded it.
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.open_issue(1)
    with monkeypatch.context() as patch:
        patch.setattr(Store, "record_draft_post", ProcessDied.raise_)
        with pytest.raises(ProcessDied):
            env.step()
    assert list(env.drafts()) == [1]

    orchestrator = env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    assert orchestrator.recover() == 1
    env.step()
    assert list(env.drafts()) == [1]
    assert env.state(TARGET, 1) == "reported"

    orchestrator.retry(TARGET, 1)
    env.step()
    assert list(env.drafts()) == [1]
    [comment] = env.github.comments_of(SHADOW, 1)
    assert "Comment with the `classification` report" in comment["body"]
    assert env.store.drafts()[0].posts == 2


def test_draft_found_after_a_crash_is_the_runs_opening_post(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Lowered to Shadow mode after the labels, the opening post lists the writes executed
    # before it; the resumed run skips them as done, so its own rendering differs from the
    # Draft GitHub accepted.
    env.set_profile(stage="publish")
    shadow_after_the_labels(env)
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.open_issue(1)
    with monkeypatch.context() as patch:
        patch.setattr(Store, "record_draft_post", ProcessDied.raise_)
        with pytest.raises(ProcessDied):
            env.step()
    assert "### Executed writes" in draft_body(env)

    orchestrator = env.start([])
    assert orchestrator.recover() == 1
    env.step()
    assert list(env.drafts()) == [1]
    assert env.github.comments_of(SHADOW, 1) == []
    assert env.store.drafts()[0].posts == 1
    assert env.state(TARGET, 1) == "reported"

    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    orchestrator = env.orchestrator
    assert orchestrator is not None
    orchestrator.retry(TARGET, 1)
    env.step()
    assert list(env.drafts()) == [1]
    assert len(env.github.comments_of(SHADOW, 1)) == 1
    assert env.store.drafts()[0].posts == 2


def interrupted_after_classification(env: Env, remote: Path) -> str:
    """Classify issue 1 on the remote's first commit, die in Reproduction, then move the
    default branch on; returns the first commit."""
    first = make_bare_repo(remote / TARGET, {"README.md": "first\n"})
    env.remotes = remote
    env.start(runner=DyingRunner(FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NEEDS_REPRO))])))
    env.open_issue(1)
    with pytest.raises(ProcessDied):
        env.step()
    commit_files(remote / TARGET, {"README.md": "second\n"}, "second")
    return first


def test_draft_a_superseded_job_opened_gets_the_new_jobs_post_appended(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    duplicate = classification_verdict(
        primary=Primary.DUPLICATE, duplicate_of=12, needs_reproduction=False
    )
    env.set_profile(stage="publish")
    env.start([(Phase.CLASSIFICATION, succeeded(duplicate))])
    env.open_issue(1)
    env.step()
    assert env.drafts() == {}
    # Reopened on GitHub, its webhook late. An operator rerun in Shadow mode opens the
    # Draft issue; the process dies before the database records it.
    env.github.issues_of(TARGET)[1]["state"] = "open"
    env.set_profile(stage="shadow")
    orchestrator = env.start([(Phase.CLASSIFICATION, succeeded(duplicate))])
    orchestrator.retry(TARGET, 1)
    with monkeypatch.context() as patch:
        patch.setattr(Store, "record_draft_post", ProcessDied.raise_)
        with pytest.raises(ProcessDied):
            env.step()
    opening = draft_body(env)

    # After the restart the reopen ends the interrupted job; a new triage runs instead.
    orchestrator = env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    assert orchestrator.recover() == 1
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert list(env.drafts()) == [1]
    assert draft_body(env) == opening
    [post] = env.github.comments_of(SHADOW, 1)
    assert "Comment with the `classification` report" in post["body"]
    assert env.store.drafts()[0].posts == 2


def test_opening_noted_by_an_older_release_keeps_its_row_with_an_unknown_job(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE draft_openings (repo TEXT NOT NULL COLLATE NOCASE,"
            " number INTEGER NOT NULL, started_at TEXT NOT NULL, PRIMARY KEY (repo, number))"
        )
        conn.execute(
            "INSERT INTO draft_openings VALUES (?, 1, '2026-12-01T12:00:00+00:00')", (TARGET,)
        )
        conn.commit()

    store = Store(path)

    assert store.draft_opening(TARGET, 1) == 0
    assert store.draft_opening(TARGET, 2) is None


def test_resumed_run_stays_on_the_commit_its_finished_phases_saw(env: Env, tmp_path: Path) -> None:
    first = interrupted_after_classification(env, tmp_path / "moving-remotes")

    orchestrator = env.start(
        [
            (Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED)),
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
        ]
    )
    orchestrator.recover()
    env.step()
    assert env.state(TARGET, 1) == "reported"
    assert env.runner.calls[0].ctx.commit == first

    # A new job takes the default branch as it is now.
    env.open_issue(2)
    env.step()
    assert env.runner.calls[1].ctx.commit != first
    assert env.state(TARGET, 2) == "reported"


def test_resumed_run_whose_commit_is_gone_fails_without_fetching_another(
    env: Env, tmp_path: Path
) -> None:
    first = interrupted_after_classification(env, tmp_path / "moving-remotes")
    shutil.rmtree(env.tmp / "clones")

    orchestrator = env.start([])
    orchestrator.recover()
    env.step()

    assert env.runner.calls == []
    assert env.state(TARGET, 1) == "failed"
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert f"pinned commit {first}" in (record.last_error or "")
    assert_no_target_writes(env)


def test_job_resumed_from_a_database_without_pinned_commits_starts_over(
    env: Env, tmp_path: Path
) -> None:
    # The job classified on the first commit under a release that did not pin commits;
    # after the upgrade its database has the pin columns, empty.
    first = interrupted_after_classification(env, tmp_path / "moving-remotes")
    with closing(sqlite3.connect(env.db)) as conn:
        conn.execute("ALTER TABLE jobs DROP COLUMN pinned_source")
        conn.execute("ALTER TABLE jobs DROP COLUMN pinned_commit")
        conn.commit()

    orchestrator = env.start(
        [
            (Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)),
            (Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED)),
        ]
    )
    assert orchestrator.recover() == 1
    env.step()

    calls = env.runner.calls
    assert [c.phase for c in calls] == [Phase.CLASSIFICATION, Phase.REPRODUCTION]
    assert calls[0].ctx.commit == calls[1].ctx.commit != first
    assert calls[0].session_ref.conversation_id is None
    assert env.state(TARGET, 1) == "reported"
