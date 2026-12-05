"""Replay: sample selection, restricted clones, Replay jobs in the queue, scoring, report and
candidate profiles.

The target repository is a local git history with a fix merged through a pull request and
later commits after it; the issue index holds the issue and its fix pull request. Replay
jobs run through the Orchestrator queue with the workflow fake runner, or with the real
``ContainerPhaseRunner`` on a fake backend when the run records are under test.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import APP_ID, DESKTOP, OPERATOR, SHADOW, TARGET, Env, profile_yaml, write_config
from kibitzbot.cli import main
from kibitzbot.clone_pool import ClonePool
from kibitzbot.config import load_config
from kibitzbot.context import ExecImages, RunContext, RunMode
from kibitzbot.github import GitHubApp
from kibitzbot.harness.agy import DEFAULT_PRINT_TIMEOUTS
from kibitzbot.index.query import IssueIndex
from kibitzbot.index.records import Event, EventKind, ItemRecord, Text
from kibitzbot.index.store import IndexStore
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import NEEDS_INFO, Platform, ProjectProfile, WriteStage
from kibitzbot.replay import ReplaySetup
from kibitzbot.replay import candidate as candidates
from kibitzbot.replay.clone import (
    ReplayCloneError,
    SourceClones,
    build_restricted_clone,
    check_restricted_clone,
    clone_pool_sources,
)
from kibitzbot.replay.report import agrees, names_fix, render, score_project
from kibitzbot.replay.samples import select_sample
from kibitzbot.runner import PhaseOutcome, PhaseRunner, SessionRef
from kibitzbot.runtime import images
from kibitzbot.runtime.cleanup import ImagePruner
from kibitzbot.runtime.docker import Docker, DockerError
from kibitzbot.runtime.environment import DockerBackend, RuntimeConfig
from kibitzbot.runtime.execution import Captured, ExecRecord
from kibitzbot.runtime.phase_runner import ContainerPhaseRunner, RerunSpec, RunSpec
from kibitzbot.service import Orchestrator, ProjectRegistry, run_lock
from kibitzbot.store import JobKind, JobStatus, ReplaySample, Store
from kibitzbot.testing.fake_agy import fake_agy_command
from kibitzbot.testing.fake_github import serve_http
from kibitzbot.testing.fake_quota import FakeQuotaReader, quota_reading
from kibitzbot.testing.fake_runner import (
    FakePhaseRunner,
    audit_failed,
    classification_verdict,
    failed,
    reproduction_verdict,
    succeeded,
)
from kibitzbot.testing.repos import git
from kibitzbot.testing.webhooks import issue_opened
from kibitzbot.verdict import (
    Primary,
    ReproductionCommand,
    ReproductionOutcome,
    Verdict,
)
from test_cli import SCRIPT
from test_runtime_cleanup import FakeImages

FILED = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
FIXED = FILED + timedelta(days=2)
ISSUE, FIX_PR, WITHHELD, UNLABELLED, ENHANCEMENT = 5, 6, 7, 8, 9
BUGGY = "def mean(v):\n    return sum(v) / (len(v) - 1)\n"


@dataclass(frozen=True)
class History:
    origin: Path
    """The repository's remote, which the clone pool fetches the default branch from."""
    base: str
    pre_fix: str
    """main just before the merge: the merge commit's first parent."""
    fix_first: str
    """The fix branch's first commit (inside the pull request, not its tip)."""
    fix: str
    """The fix branch's last commit (second parent)."""
    merge: str
    later: str
    """After the fix, tagged and on another branch too."""
    side: str
    """Only on a release branch, never merged into main."""


@pytest.fixture
def history(env: Env) -> History:
    env.remotes = env.tmp / "origin"
    repo = env.remotes / "example" / "widgets"
    repo.mkdir(parents=True)
    git("-C", str(repo), "init", "-q", "-b", "main")
    (repo / "calc.py").write_text(BUGGY)
    git("-C", str(repo), "add", ".")
    git("-C", str(repo), "commit", "-q", "-m", "base")
    base = git("-C", str(repo), "rev-parse", "HEAD")
    git("-C", str(repo), "checkout", "-q", "-b", "fix-mean")
    (repo / "test_calc.py").write_text("assert mean([2, 4]) == 3\n")
    git("-C", str(repo), "add", ".")
    git("-C", str(repo), "commit", "-q", "-m", "test mean")
    fix_first = git("-C", str(repo), "rev-parse", "HEAD")
    (repo / "calc.py").write_text("def mean(v):\n    return sum(v) / len(v)\n")
    git("-C", str(repo), "commit", "-q", "-am", "fix mean")
    fix = git("-C", str(repo), "rev-parse", "HEAD")
    git("-C", str(repo), "checkout", "-q", "main")
    (repo / "README").write_text("calc\n")
    git("-C", str(repo), "add", ".")
    git("-C", str(repo), "commit", "-q", "-m", "docs")
    pre_fix = git("-C", str(repo), "rev-parse", "HEAD")
    git("-C", str(repo), "merge", "-q", "--no-ff", "-m", "Merge pull request #6", "fix-mean")
    merge = git("-C", str(repo), "rev-parse", "HEAD")
    (repo / "NEWS").write_text("mean fixed\n")
    git("-C", str(repo), "add", ".")
    git("-C", str(repo), "commit", "-q", "-m", "news")
    later = git("-C", str(repo), "rev-parse", "HEAD")
    git("-C", str(repo), "tag", "-a", "v2", "-m", "v2")
    git("-C", str(repo), "branch", "next")
    git("-C", str(repo), "checkout", "-q", "-b", "release", base)
    (repo / "calc.py").write_text("def mean(v):\n    return 3.0\n")
    git("-C", str(repo), "commit", "-q", "-am", "hotfix")
    side = git("-C", str(repo), "rev-parse", "HEAD")
    git("-C", str(repo), "checkout", "-q", "main")
    return History(repo, base, pre_fix, fix_first, fix, merge, later, side)


# Issue index ----------------------------------------------------------------------------


def _issue(
    number: int,
    *,
    labels: tuple[str, ...] = ("bug",),
    body: Text | None = None,
    state: str = "closed",
    events: Sequence[Event] = (),
    repo: str = TARGET,
) -> ItemRecord:
    return ItemRecord(
        repo=repo,
        number=number,
        is_pull_request=False,
        author="reporter",
        created_at=FILED,
        title=f"mean() is wrong ({number})",
        body=body or Text("mean([2, 4]) gives 6.0", None),
        state=state,
        state_reason="completed" if state == "closed" else None,
        labels=labels,
        updated_at=FIXED,
        fetched_at=FIXED + timedelta(days=1),
        events=tuple(events),
    )


def _labeled(label: str, after: timedelta) -> Event:
    return Event(EventKind.LABELED, FILED + after, label=label)


def _closed_by_pr(number: int = FIX_PR) -> Event:
    return Event(
        EventKind.CLOSED,
        FIXED,
        reason="completed",
        pr_repo=TARGET,
        pr_number=number,
        pr_merged_at=FIXED,
    )


def _pull_request(number: int, merge: str, repo: str = TARGET) -> ItemRecord:
    return ItemRecord(
        repo=repo,
        number=number,
        is_pull_request=True,
        author="maintainer",
        created_at=FILED + timedelta(days=1),
        title="Fix mean",
        body=Text("Fixes the mean", None),
        state="closed",
        state_reason=None,
        labels=(),
        updated_at=FIXED,
        fetched_at=FIXED + timedelta(days=1),
        events=(Event(EventKind.MERGED, FIXED, commit=merge),),
    )


def _index(env: Env, *records: ItemRecord) -> IndexStore:
    store = IndexStore(env.db)
    for record in records:
        store.put(record)
    return store


def _standard_index(env: Env, history: History) -> None:
    _index(
        env,
        _issue(ISSUE, events=[_labeled("bug", timedelta(seconds=2)), _closed_by_pr()]),
        _pull_request(FIX_PR, history.merge),
    )


# Service with Replay ---------------------------------------------------------------------


def _quota(env: Env, weekly: float = 0.95, five_hour: float = 0.95) -> FakeQuotaReader:
    env.quota = FakeQuotaReader(
        quota_reading(
            weekly,
            five_hour,
            weekly_reset=env.clock.now + timedelta(days=3.5),
            five_hour_reset=env.clock.now + timedelta(hours=2.5),
        )
    )
    return env.quota


def _app(env: Env) -> GitHubApp:
    return GitHubApp(
        APP_ID,
        env.private_key,
        transport=env.github.transport(),
        clock=env.clock,
        installation_lookup=env.store.installation_for,
    )


def _pool(env: Env, app: GitHubApp) -> ClonePool:
    return ClonePool(env.tmp / "clones", f"{env.remotes}/{{repo}}", app.installation_token)


def _sources(env: Env) -> SourceClones:
    app = _app(env)
    return clone_pool_sources(_pool(env, app), app)


def _start(env: Env, runner: PhaseRunner) -> Orchestrator:
    """``env.start`` plus Replay over the test's index and clone pool."""
    env.start(runner=runner)
    app = _app(env)
    pool = _pool(env, app)
    env.orchestrator = Orchestrator(
        env.store,
        app,
        ProjectRegistry(env.profiles, app),
        runner,
        shadow_repo=SHADOW,
        operator=OPERATOR,
        app_slug="kibitzbot",
        clones=pool,
        clock=env.clock,
        alerter=env.alerter,
        quota=env.quota,
        replay=ReplaySetup(
            IssueIndex(IndexStore(env.db)),
            clone_pool_sources(pool, app),
            env.tmp / "state" / "replay",
        ),
    )
    return env.orchestrator


def _assert_no_github_write_or_draft(env: Env) -> None:
    assert env.github.writes == []
    assert env.store.drafts() == []
    assert env.store.writes_for(TARGET, ISSUE) == []
    assert env.store.get_issue(TARGET, ISSUE) is None


# Selection ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "events",
    [
        pytest.param([_closed_by_pr()], id="closed-by-the-pull-request"),
        pytest.param(None, id="closed-by-the-merge-commit"),
        pytest.param(
            [
                Event(
                    EventKind.CONNECTED,
                    FIXED,
                    pr_repo=TARGET,
                    pr_number=FIX_PR,
                    pr_merged_at=FIXED,
                ),
                Event(EventKind.CLOSED, FIXED, reason="completed"),
            ],
            id="connected-in-the-sidebar",
        ),
    ],
)
def test_pre_fix_is_the_merge_commits_first_parent_and_post_fix_the_merge_commit(
    env: Env, history: History, events: list[Event] | None
) -> None:
    if events is None:
        events = [
            Event(
                EventKind.CROSS_REFERENCED,
                FIXED,
                pr_repo=TARGET,
                pr_number=FIX_PR,
                pr_merged_at=FIXED,
            ),
            Event(EventKind.CLOSED, FIXED, reason="completed", commit=history.merge),
        ]
    labeled = [_labeled("bug", timedelta(seconds=2)), _labeled("ready", timedelta(days=1))]
    _index(
        env,
        _issue(ISSUE, labels=("bug", "ready"), events=[*labeled, *events]),
        _pull_request(FIX_PR, history.merge),
    )

    sample = select_sample(
        IssueIndex(IndexStore(env.db)),
        _sources(env),
        TARGET,
        ISSUE,
        env.clock.now,
    )

    assert sample.excluded is None
    assert (sample.fix_pr, sample.merge_commit, sample.pre_fix_commit) == (
        FIX_PR,
        history.merge,
        history.pre_fix,
    )
    assert sample.created_at == FILED
    assert sample.body == "mean([2, 4]) gives 6.0"
    assert sample.labels == ("bug", "ready")
    assert sample.filed_labels == ("bug",)


def _merge_bringing_nothing(h: History) -> str:
    """A second pull request merging the fix branch into main after #6 already brought it:
    its merge commit's tree is its first parent's. Returns the merge commit; main points
    at it."""
    repo = str(h.origin)
    tree = git("-C", repo, "rev-parse", f"{h.later}^{{tree}}")
    merge = git("-C", repo, "commit-tree", tree, "-p", h.later, "-p", h.fix, "-m", "Merge #11")
    git("-C", repo, "update-ref", "refs/heads/main", merge)
    return merge


@pytest.mark.parametrize(
    ("records", "reason"),
    [
        pytest.param(lambda h: [_issue(ISSUE, state="open")], "not closed", id="open"),
        pytest.param(
            lambda h: [
                _issue(
                    ISSUE,
                    events=[
                        Event(
                            EventKind.CROSS_REFERENCED,
                            FIXED,
                            pr_repo=TARGET,
                            pr_number=FIX_PR,
                            pr_merged_at=FIXED,
                        ),
                        Event(EventKind.CLOSED, FIXED, reason="completed"),
                    ],
                ),
                _pull_request(FIX_PR, h.merge),
            ],
            "no merged fix pull request",
            id="only-mentioned",
        ),
        pytest.param(
            lambda h: [
                _issue(
                    ISSUE,
                    events=[
                        Event(
                            EventKind.CONNECTED,
                            FIXED,
                            pr_repo=TARGET,
                            pr_number=FIX_PR,
                            pr_merged_at=FIXED,
                        ),
                        Event(
                            EventKind.CONNECTED,
                            FIXED,
                            pr_repo=TARGET,
                            pr_number=10,
                            pr_merged_at=FIXED,
                        ),
                        Event(EventKind.CLOSED, FIXED, reason="completed"),
                    ],
                ),
                _pull_request(FIX_PR, h.merge),
                _pull_request(10, h.later),
            ],
            "ambiguous fix",
            id="ambiguous",
        ),
        pytest.param(
            lambda h: [_issue(ISSUE, events=[_closed_by_pr()]), _pull_request(FIX_PR, "f" * 40)],
            "is not in the default branch's history",
            id="merge-commit-unknown",
        ),
        pytest.param(
            lambda h: [_issue(ISSUE, events=[_closed_by_pr()]), _pull_request(FIX_PR, h.side)],
            "is not in the default branch's history",
            id="merged-outside-the-default-branch",
        ),
        pytest.param(
            lambda h: [
                _issue(ISSUE, events=[_closed_by_pr(11)]),
                _pull_request(11, _merge_bringing_nothing(h)),
            ],
            "its merge commit has the same content as its first parent",
            id="fix-already-in-the-default-branch",
        ),
        pytest.param(
            lambda h: [
                _issue(
                    ISSUE,
                    body=Text("edited later", FILED + timedelta(days=1), revisions=None),
                    events=[_closed_by_pr(11)],
                ),
                _pull_request(11, _merge_bringing_nothing(h)),
            ],
            "the issue text as filed cannot be rebuilt",
            id="text-withheld-and-fix-already-in-the-default-branch",
        ),
    ],
)
def test_samples_without_a_usable_fix_are_excluded(
    env: Env, history: History, records: Any, reason: str
) -> None:
    _index(env, *records(history))

    sample = select_sample(
        IssueIndex(IndexStore(env.db)),
        _sources(env),
        TARGET,
        ISSUE,
        env.clock.now,
    )

    assert sample.excluded is not None
    assert reason in sample.excluded


# Restricted clone -----------------------------------------------------------------------


def test_restricted_clone_holds_the_commit_and_its_ancestors_only(
    env: Env, history: History, tmp_path: Path
) -> None:
    clone = tmp_path / "restricted"

    facts = build_restricted_clone(history.origin, history.pre_fix, clone)

    assert facts["commits"] == 2
    assert set(git("-C", str(clone), "rev-list", "--all").split()) == {
        history.base,
        history.pre_fix,
    }
    for later in (history.fix_first, history.fix, history.merge, history.later, history.side):
        assert (
            subprocess.run(
                ["git", "-C", str(clone), "cat-file", "-e", later], capture_output=True
            ).returncode
            != 0
        )
    assert git("-C", str(clone), "remote") == ""
    assert git("-C", str(clone), "for-each-ref") == f"{history.pre_fix} commit\trefs/heads/replay"
    assert git("-C", str(clone), "tag") == ""
    assert not (clone / "logs").exists()
    assert not (clone / "FETCH_HEAD").exists()
    assert not (clone / "packed-refs").exists()


def test_restricted_clone_check_catches_an_unreachable_newer_object(
    env: Env, history: History, tmp_path: Path
) -> None:
    clone = tmp_path / "restricted"
    build_restricted_clone(history.origin, history.pre_fix, clone)
    # The fix's objects sneak in without any ref pointing at them.
    git(
        "-C",
        str(clone),
        "fetch",
        "-q",
        "--no-tags",
        "--no-write-fetch-head",
        str(history.origin),
        history.fix,
    )

    with pytest.raises(ReplayCloneError, match="not reachable"):
        check_restricted_clone(clone, history.pre_fix)


# Replay jobs on the real Phase runner (fake backend) ------------------------------------

CONVERSATION = "00000000-0000-4000-8000-0000000014a1"
REPRO_COMMAND = "python3 test_mean.py"
REPRO_TEST = "import calc\nassert calc.mean([2, 4]) == 3.0, calc.mean([2, 4])\n"
ASSERTION = "AssertionError: 6.0\n"


def _recording(directory: Path, verdict: Verdict) -> Path:
    directory.mkdir(parents=True)
    output = json.loads(json.dumps(asdict(verdict)))
    events = [
        {"event": "init", "conversation_id": CONVERSATION, "init": {}},
        {
            "event": "result",
            "result": {
                "conversation_id": CONVERSATION,
                "status": "SUCCESS",
                "structured_output": output,
                "usage": {"input_tokens": 10, "total_tokens": 12},
                "duration_seconds": 3.0,
                "num_turns": 1,
            },
        },
    ]
    (directory / "stdout").write_text("".join(json.dumps(e) + "\n" for e in events))
    (directory / "stderr").write_text("")
    (directory / "meta.json").write_text('{"exit_code": 0}')
    return directory


class _Environment:
    def __init__(self, spec: RunSpec, recording: Path) -> None:
        self.agent = f"kibitz-{spec.run_id}"
        self.log_dir = spec.run_dir / "out"
        self.launcher_home = spec.run_dir / "launcher"
        self.log_dir.mkdir()
        self.launcher_home.mkdir()
        self._spec = spec
        self._recording = recording

    def agy_command(self) -> tuple[str, ...]:
        launch = self._spec.run_dir / "launch.json"
        launch.write_text(
            json.dumps(
                {
                    "docker": list(
                        fake_agy_command(self._recording, self._spec.run_dir / "invocation.json")
                    ),
                    "env": {"PATH": os.environ["PATH"]},
                    "log_dir": str(self.log_dir),
                    "log_mount": str(self.log_dir),
                    "tee_dir": str(self._spec.record_dir),
                }
            )
        )
        return (sys.executable, "-m", "kibitzbot.runtime.launch", str(launch))

    def mcp_initialized(self) -> bool:
        return True

    def evidence(self) -> Mapping[str, Any]:
        return {}

    def close(self) -> None:
        pass


class _Sandbox:
    def __init__(self, spec: RerunSpec) -> None:
        self.spec = spec
        self.history = set(git("-C", str(spec.worktree), "rev-list", "--all").split())

    def run(self, command: str, cwd: str) -> Captured:
        return Captured(1, False, "", ASSERTION, 0.1)

    def close(self) -> None:
        pass


class _Backend:
    """Phases in order: a recording each; the agent writes the reproduction test."""

    def __init__(self, recordings: Sequence[Path]) -> None:
        self._recordings = list(recordings)
        self.opened: list[tuple[RunSpec, set[str]]] = []
        self.sandboxes: list[_Sandbox] = []

    def open(self, spec: RunSpec) -> _Environment:
        self.opened.append((spec, set(git("-C", str(spec.worktree), "rev-list", "--all").split())))
        (spec.worktree / "test_mean.py").write_text(REPRO_TEST)
        record = ExecRecord(REPRO_COMMAND, ".", 1, False, "", ASSERTION, 0.1, "t")
        (spec.record_dir / "exec.jsonl").write_text(json.dumps(asdict(record)) + "\n")
        return _Environment(spec, self._recordings.pop(0))

    def open_exec(self, spec: RerunSpec) -> _Sandbox:
        sandbox = _Sandbox(spec)
        self.sandboxes.append(sandbox)
        return sandbox

    def remove(self, path: Path) -> None:
        shutil.rmtree(path)


def test_both_versions_and_the_rerun_work_from_the_restricted_clone_and_write_nothing(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    recordings = env.tmp / "recordings"
    backend = _Backend(
        [
            _recording(recordings / "pre-c", classification_verdict()),
            _recording(
                recordings / "pre-r",
                reproduction_verdict(
                    commands=(ReproductionCommand(REPRO_COMMAND, 1, "AssertionError: 6.0"),),
                ),
            ),
            _recording(
                recordings / "post-c",
                classification_verdict(needs_reproduction=False, fixed_in="#6"),
            ),
        ]
    )
    records = env.tmp / "records"
    runner = ContainerPhaseRunner(
        backend=backend,
        runs_dir=env.tmp / "runs",
        records_dir=records,
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )
    service = _start(env, runner)

    _, jobs = service.queue_replay(TARGET, ISSUE)
    env.step()

    pre_job, post_job = (env.store.job(j) for j in jobs)
    assert pre_job.result == "reproduction: reproduced (audit passed)"
    assert post_job.result == "classified: bug"
    pre_clone = str(env.tmp / "state" / "replay" / f"job-{pre_job.id}")
    post_clone = str(env.tmp / "state" / "replay" / f"job-{post_job.id}")
    pool = env.tmp / "clones" / "example" / "widgets"
    # Every worktree came from the job's restricted clone, cut at the job's commit.
    ancestors_pre = {history.base, history.pre_fix}
    ancestors_post = {history.base, history.pre_fix, history.fix_first, history.fix, history.merge}
    assert [(str(s.ctx.source), s.ctx.commit, seen) for s, seen in backend.opened] == [
        (pre_clone, history.pre_fix, ancestors_pre),
        (pre_clone, history.pre_fix, ancestors_pre),
        (post_clone, history.merge, ancestors_post),
    ]
    assert {s.ctx.as_of for s, _ in backend.opened} == {FILED}
    assert all(s.ctx.mode is RunMode.REPLAY and not s.web_search for s, _ in backend.opened)
    [sandbox] = backend.sandboxes
    assert sandbox.history == ancestors_pre
    summaries = [
        json.loads((records / spec.run_id / "run.json").read_text()) for spec, _ in backend.opened
    ]
    assert [s["source"] for s in summaries] == [pre_clone, pre_clone, post_clone]
    assert str(pool) not in json.dumps(summaries)
    reproduction = summaries[1]
    assert (reproduction["rerun_source"], reproduction["rerun_checkout"]) == (
        pre_clone,
        history.pre_fix,
    )
    assert (reproduction["audit_first_step"], reproduction["audit"]) == ("passed", "passed")
    facts = env.store.replay_job(pre_job.id).clone_facts
    assert facts is not None
    assert (facts["commit"], facts["commits"], facts["refs"], facts["remotes"]) == (
        history.pre_fix,
        2,
        ["refs/heads/replay"],
        [],
    )
    # Restricted clones are gone once their job ends; the source was the clone pool's bare
    # clone, synced with the default branch.
    assert not (env.tmp / "state" / "replay" / f"job-{pre_job.id}").exists()
    assert git("-C", str(pool), "rev-parse", "--is-bare-repository", "refs/heads/main") == (
        f"true\n{history.later}"
    )
    _assert_no_github_write_or_draft(env)


def test_commands_claimed_with_another_outcome_are_audited_but_not_rerun(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    recordings = env.tmp / "recordings"
    # The record has the command exiting 1; the Verdict claims it exited 0.
    unconfirmed = reproduction_verdict(
        outcome=ReproductionOutcome.PLATFORM_UNAVAILABLE,
        commands=(ReproductionCommand(REPRO_COMMAND, 0, ""),),
        required_platform="windows",
        static_findings="Only the Windows registry path is affected.",
    )
    backend = _Backend(
        [
            _recording(recordings / "pre-c", classification_verdict()),
            _recording(recordings / "pre-r", unconfirmed),
            _recording(recordings / "post-c", NO_REPRO),
        ]
    )
    runner = ContainerPhaseRunner(
        backend=backend,
        runs_dir=env.tmp / "runs",
        records_dir=env.tmp / "records",
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )
    service = _start(env, runner)

    _, (pre, _post) = service.queue_replay(TARGET, ISSUE)
    env.step()

    assert env.store.job(pre).result == "reproduction: not_reproduced (audit failed)"
    assert backend.sandboxes == []


def test_docker_unavailable_fails_replay_jobs_as_runtime_error_and_the_queue_goes_on(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    backend = DockerBackend(
        RuntimeConfig(
            state_dir=env.tmp / "runtime",
            profiles_dir=env.profiles,
            docker=Docker(binary=shutil.which("false") or "false"),
        )
    )
    runner = ContainerPhaseRunner(
        backend=backend,
        runs_dir=backend.layout.runs,
        records_dir=backend.layout.records,
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )
    service = _start(env, runner)

    _, jobs = service.queue_replay(TARGET, ISSUE)
    env.step()

    assert [env.store.job(j).result for j in jobs] == [
        "failed: classification: runtime_error",
        "failed: classification: runtime_error",
    ]
    _assert_no_github_write_or_draft(env)


# Queue, gate and exclusion ---------------------------------------------------------------


class _Recorder:
    """Fake runner recording which issue and version each phase ran for."""

    def __init__(self, env: Env, script: Sequence[tuple[Phase, PhaseOutcome]]) -> None:
        self._inner = FakePhaseRunner(script)
        self._env = env
        self.calls: list[tuple[int, str, Phase]] = []
        self.during_first: Any = None

    def run(
        self,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        session_ref: SessionRef,
    ) -> PhaseOutcome:
        self.calls.append((issue.number, ctx.mode.value, phase))
        if self.during_first is not None:
            hook, self.during_first = self.during_first, None
            hook()
        return self._inner.run(ctx, issue, phase, profile, session_ref)


NO_REPRO = classification_verdict(needs_reproduction=False)


def test_live_work_that_arrives_during_a_replay_run_goes_before_the_next_replay_job(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = _Recorder(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(reproduction_verdict())),
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
        ],
    )
    service = _start(env, runner)
    service.queue_replay(TARGET, ISSUE)
    env.github.add_issue(TARGET, 1, title="t", body="b", author="someone")
    # A new issue arrives while the pre-fix Classification is running.
    runner.during_first = lambda: env.deliver("issues", issue_opened(TARGET, 1, "someone"))

    env.step()

    assert runner.calls == [
        (ISSUE, "replay", Phase.CLASSIFICATION),
        (ISSUE, "replay", Phase.REPRODUCTION),  # the running Replay job is not cut short
        (1, "live", Phase.CLASSIFICATION),
        (ISSUE, "replay", Phase.CLASSIFICATION),
    ]
    assert env.store.jobs(JobStatus.QUEUED) == []


def test_replay_jobs_do_not_start_below_the_quota_reserve(env: Env, history: History) -> None:
    _standard_index(env, history)
    _quota(env, weekly=0.25)  # 3.5 of 7 days left: the line is 30% + c; 5h is fine
    runner = _Recorder(env, [])
    service = _start(env, runner)

    _, jobs = service.queue_replay(TARGET, ISSUE)
    env.step()

    assert runner.calls == []
    assert [j.id for j in env.store.jobs(JobStatus.QUEUED)] == jobs


def test_a_failed_phase_ends_the_job_without_writes(env: Env, history: History) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = _Recorder(
        env,
        [
            (Phase.CLASSIFICATION, failed(ErrorKind.SOFT_DENIED)),
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
        ],
    )
    service = _start(env, runner)
    _, (pre, post) = service.queue_replay(TARGET, ISSUE)

    env.step()

    assert env.store.job(pre).result == "failed: classification: soft_denied"
    assert env.store.job(post).result == "classified: bug"
    _assert_no_github_write_or_draft(env)
    # Queueing the issue again retries only the version without a result.
    again = service.queue_replay(TARGET, ISSUE)[1]
    assert [env.store.job(j).kind for j in again] == [JobKind.REPLAY_PRE_FIX]


def test_a_version_that_failed_after_succeeding_is_queued_again_without_again(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = _Recorder(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
            # Replayed again with --again: the pre-fix run fails this time.
            (Phase.CLASSIFICATION, failed(ErrorKind.SOFT_DENIED)),
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
        ],
    )
    service = _start(env, runner)
    service.queue_replay(TARGET, ISSUE)
    env.step()
    _, (pre, _) = service.queue_replay(TARGET, ISSUE, again=True)
    env.step()
    assert env.store.job(pre).result == "failed: classification: soft_denied"
    project = score_project(env.store, TARGET, _profile())
    # The report goes by the latest result: the failed one, so the sample is not evaluated.
    assert project.evaluated() == []

    # A plain retry, as for a version that never succeeded, queues the failed version.
    again = service.queue_replay(TARGET, ISSUE)[1]
    assert [env.store.job(j).kind for j in again] == [JobKind.REPLAY_PRE_FIX]


OTHER_FIX = 10
"""A second fix pull request, squash-merged as ``History.later`` (its first parent is
``History.merge``)."""


def _refixed(env: Env, history: History) -> None:
    """The issue index now says pull request ``OTHER_FIX`` fixed the issue (it was reopened,
    say, and closed again by another fix)."""
    _index(
        env,
        replace(
            _issue(ISSUE, events=[_labeled("bug", timedelta(seconds=2)), _closed_by_pr(OTHER_FIX)]),
            fetched_at=FIXED + timedelta(days=2),
        ),
        _pull_request(OTHER_FIX, history.later),
    )


def _fixed_by_the_first_pull_request_again(env: Env, history: History) -> None:
    """The issue index says pull request ``FIX_PR`` fixed the issue after all."""
    _index(
        env,
        replace(
            _issue(ISSUE, events=[_labeled("bug", timedelta(seconds=2)), _closed_by_pr()]),
            fetched_at=FIXED + timedelta(days=3),
        ),
    )


def test_reselecting_back_to_the_first_fix_replays_the_jobs_that_never_ran(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = _Recorder(
        env,
        [(Phase.CLASSIFICATION, succeeded(NO_REPRO)), (Phase.CLASSIFICATION, succeeded(NO_REPRO))],
    )
    service = _start(env, runner)
    _, first = service.queue_replay(TARGET, ISSUE)  # neither runs before the next selection
    _refixed(env, history)
    _, second = service.queue_replay(TARGET, ISSUE)
    _fixed_by_the_first_pull_request_again(env, history)

    sample, jobs = service.queue_replay(TARGET, ISSUE)

    assert sample.fix_pr == FIX_PR
    assert [(env.store.job(j).kind, env.store.replay_job(j).commit) for j in jobs] == [
        (JobKind.REPLAY_PRE_FIX, history.pre_fix),
        (JobKind.REPLAY_POST_FIX, history.merge),
    ]
    assert set(jobs).isdisjoint(first + second)
    # The superseded jobs never ran: nothing is scored or evaluated, they are only listed.
    project = score_project(env.store, TARGET, _profile())
    assert project.jobs == []
    lines = render(project, env.store)
    assert lines[1].endswith("; 0 evaluated on both versions")
    for job in first + second:
        assert any(f"job {job}: done - superseded" in line for line in lines)

    env.step()

    assert len(runner.calls) == 2
    assert [s.number for s in score_project(env.store, TARGET, _profile()).evaluated()] == [ISSUE]
    # Selecting the same fix again (to record its commits, say) replays nothing.
    assert service.queue_replay(TARGET, ISSUE)[1] == []


def test_reselecting_another_fix_replays_both_versions_and_scores_none_of_the_old_runs(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    fixed = replace(NO_REPRO, fixed_in=f"#{FIX_PR}")
    runner = _Recorder(
        env, [(Phase.CLASSIFICATION, succeeded(fixed)), (Phase.CLASSIFICATION, succeeded(fixed))]
    )
    service = _start(env, runner)
    service.queue_replay(TARGET, ISSUE)
    env.step()
    # The same fix again (say, to record its pull request's commits) replays nothing.
    assert service.queue_replay(TARGET, ISSUE)[1] == []

    _refixed(env, history)
    sample, jobs = service.queue_replay(TARGET, ISSUE)

    assert (sample.fix_pr, sample.pre_fix_commit, sample.merge_commit) == (
        OTHER_FIX,
        history.merge,
        history.later,
    )
    assert [(env.store.job(j).kind, env.store.replay_job(j).commit) for j in jobs] == [
        (JobKind.REPLAY_PRE_FIX, history.merge),
        (JobKind.REPLAY_POST_FIX, history.later),
    ]
    # Until they run, the runs for the earlier fix score nothing for this one.
    assert score_project(env.store, TARGET, _profile()).jobs == []


def test_jobs_queued_for_an_earlier_fix_never_run_after_reselection(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = _Recorder(
        env,
        [(Phase.CLASSIFICATION, succeeded(NO_REPRO)), (Phase.CLASSIFICATION, succeeded(NO_REPRO))],
    )
    service = _start(env, runner)
    _, (old_pre, old_post) = service.queue_replay(TARGET, ISSUE)
    # The service has the old pre-fix job running when the issue is selected again.
    claimed = env.store.claim()
    assert claimed is not None
    assert claimed.id == old_pre

    _refixed(env, history)
    _, jobs = service.queue_replay(TARGET, ISSUE)
    # The old pre-fix job then goes back to the queue (a login problem, say).
    env.store.requeue_job(old_pre, "classification: auth_failed")
    env.step()

    assert old_pre not in jobs
    assert old_post not in jobs
    assert [env.store.replay_job(j).commit for j in jobs] == [history.merge, history.later]
    assert all(env.store.job(j).result == "classified: bug" for j in jobs)
    for old in (old_pre, old_post):
        assert env.store.runs_of(old) == []
        assert (env.store.job(old).result or "").startswith("superseded")
    assert len(runner.calls) == 2


def test_report_counts_the_samples_evaluated_on_both_versions(env: Env, history: History) -> None:
    _index(
        env,
        _issue(ISSUE, events=[_closed_by_pr()]),
        _issue(UNLABELLED, labels=("ready",), events=[_closed_by_pr()]),
        _issue(ENHANCEMENT, labels=("enhancement",), events=[_closed_by_pr()]),
        _pull_request(FIX_PR, history.merge),
    )
    _quota(env)
    runner = _Recorder(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),  # #5 pre-fix
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),  # #5 post-fix
            (Phase.CLASSIFICATION, failed(ErrorKind.SOFT_DENIED)),  # #8 pre-fix
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),  # #8 post-fix
        ],
    )
    service = _start(env, runner)
    for number in (ISSUE, UNLABELLED):
        service.queue_replay(TARGET, number)
    env.step()
    service.queue_replay(TARGET, ENHANCEMENT)  # queued, not run yet

    lines = render(score_project(env.store, TARGET, _profile()), env.store)

    # Only #5 has a result on both versions; #8 failed one, #9 has run neither.
    assert lines[1] == (
        "  samples: 3 selected, 3 runnable, 0 excluded; 1 evaluated on both versions"
    )


def test_platform_unavailable_comes_from_classification_without_reproduction(
    env: Env, history: History
) -> None:
    repo = history.origin.parent / "desktop"
    shutil.copytree(history.origin, repo)
    _index(
        env,
        _issue(ISSUE, repo=DESKTOP, events=[replace(_closed_by_pr(), pr_repo=DESKTOP)]),
        _pull_request(FIX_PR, history.merge, repo=DESKTOP),
    )
    _quota(env)
    static = classification_verdict(
        static_findings="mean divides by len - 1", code_refs=("calc.py:2",)
    )
    runner = _Recorder(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(static, audit=AuditStatus.PASSED)),
            (Phase.CLASSIFICATION, succeeded(static)),
        ],
    )
    service = _start(env, runner)
    _, (pre, post) = service.queue_replay(DESKTOP, ISSUE)

    env.step()

    assert env.store.job(pre).result == "platform_unavailable"
    assert env.store.job(post).result == "classified: bug"
    assert [c[2] for c in runner.calls] == [Phase.CLASSIFICATION, Phase.CLASSIFICATION]
    assert env.github.writes == []


def test_a_sample_whose_text_cannot_be_rebuilt_is_excluded_listed_and_not_run(
    env: Env, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    edited = Text("edited later", FILED + timedelta(days=1), revisions=None)
    _index(
        env,
        _issue(WITHHELD, body=edited, events=[_closed_by_pr()]),
        _pull_request(FIX_PR, history.merge),
    )
    _quota(env)
    runner = _Recorder(env, [])
    service = _start(env, runner)

    sample, jobs = service.queue_replay(TARGET, WITHHELD)
    env.step()

    assert "withheld" in (sample.excluded or "")
    assert jobs == []
    assert runner.calls == []
    with serve_http(env.github) as url:
        config = write_config(env, url)
        assert main(["--config", str(config), "replay", "report", TARGET]) == 0
    out = capsys.readouterr().out
    assert "samples: 1 selected, 0 runnable, 1 excluded" in out
    assert f"  #{WITHHELD}: the issue text as filed cannot be rebuilt" in out


# Scoring ----------------------------------------------------------------------------------


def _profile(proposal: str | None = "enhancement") -> ProjectProfile:
    labels = {p.value: p.value for p in Primary}
    labels["proposal"] = proposal
    labels["duplicate"] = None
    return ProjectProfile(
        repo=TARGET,
        exec_image="python:3.12-slim",
        reproduction_platforms=(Platform.LINUX,),
        label_map={**labels, NEEDS_INFO: "needs-info"},
        write_stage=WriteStage.SHADOW,
    )


@pytest.mark.parametrize(
    ("primary", "actual", "expected"),
    [
        (Primary.BUG, ("bug",), True),
        (Primary.ENHANCEMENT, ("bug",), False),
        (Primary.PROPOSAL, ("enhancement",), True),  # both map to the enhancement label
        (Primary.DUPLICATE, ("bug",), False),  # duplicate maps to no label
        (Primary.BUG, ("Bug",), True),
        (Primary.BUG, (), None),  # nothing to compare with: not counted
    ],
)
def test_agreement_is_judged_in_label_space(
    primary: Primary, actual: tuple[str, ...], expected: bool | None
) -> None:
    assert agrees(primary, actual, _profile()) is expected


MERGE = "1234567890abcdef1234567890abcdef12345678"
SECOND_PARENT = "abcdef0123456789abcdef0123456789abcdef01"
INSIDE = "fedcba9876543210fedcba9876543210fedcba98"
"""A commit inside the pull request whose 7- and 8-digit prefixes are ambiguous in the
repository: 9 digits name it."""
PR_COMMITS = ((MERGE, 7), (SECOND_PARENT, 7), (INSIDE, 9))


@pytest.mark.parametrize(
    ("fixed_in", "expected"),
    [
        ("#6", True),
        ("6", True),
        ("PR #6", True),
        ("pull request 6", True),
        ("example/widgets#6", True),
        ("https://github.com/example/widgets/pull/6", True),
        ("https://github.com/example/widgets/commit/1234567", True),
        ("fixed by 1234567890ab", True),
        ("", False),
        ("#60", False),
        ("#5", False),
        ("other/repo#6", False),
        ("https://github.com/other/repo/pull/6", False),
        ("123456", False),  # too short for a commit, and not the PR
        ("abcdef2", False),
        # Commits only the pull request brings: full id or an unambiguous prefix.
        (SECOND_PARENT, True),
        ("fixed in abcdef0", True),
        ("https://github.com/example/widgets/commit/abcdef0123", True),
        ("fedcba987", True),
        ("fedcba98", False),  # ambiguous prefix
        ("fedcba9", False),  # ambiguous prefix
        ("https://github.com/other/repo/commit/abcdef0", False),
    ],
)
def test_fixed_in_must_name_the_fix_pull_request_its_merge_commit_or_its_own_commits(
    fixed_in: str, expected: bool
) -> None:
    assert names_fix(fixed_in, TARGET, FIX_PR, MERGE, PR_COMMITS) is expected


AMBIGUOUS_MERGE = ((MERGE, 9), (SECOND_PARENT, 7), (INSIDE, 9))
"""The same pull request, where the merge commit's 7- and 8-digit prefixes are ambiguous."""


@pytest.mark.parametrize(
    ("fixed_in", "pr_commits", "expected"),
    [
        ("1234567", AMBIGUOUS_MERGE, False),
        ("fixed by 12345678", AMBIGUOUS_MERGE, False),
        ("https://github.com/example/widgets/commit/1234567", AMBIGUOUS_MERGE, False),
        ("123456789", AMBIGUOUS_MERGE, True),
        (MERGE, AMBIGUOUS_MERGE, True),
        ("#6", AMBIGUOUS_MERGE, True),
        # Selected before the commits were recorded: no prefix is known to be unambiguous.
        ("1234567", (), False),
        (MERGE, (), True),
        ("#6", (), True),
    ],
)
def test_an_ambiguous_prefix_of_the_merge_commit_does_not_count(
    fixed_in: str, pr_commits: tuple[tuple[str, int], ...], expected: bool
) -> None:
    assert names_fix(fixed_in, TARGET, FIX_PR, MERGE, pr_commits) is expected


def test_fixed_in_recognizes_commits_inside_the_pull_request_but_not_before_it(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    sample = select_sample(
        IssueIndex(IndexStore(env.db)), _sources(env), TARGET, ISSUE, env.clock.now
    )
    env.store.save_replay_sample(sample)
    sample = env.store.replay_sample(TARGET, ISSUE)
    assert sample is not None
    shortest = {
        commit: len(git("-C", str(history.origin), "rev-parse", "--short=7", commit))
        for commit in (history.merge, history.fix, history.fix_first)
    }
    assert dict(sample.pr_commits) == shortest

    def recognized(fixed_in: str) -> bool:
        return names_fix(
            fixed_in,
            TARGET,
            FIX_PR,
            sample.merge_commit or "",
            sample.pr_commits,
        )

    # The second parent and an intermediate commit of the pull request.
    for commit in (history.fix, history.fix_first):
        assert recognized(commit)
        assert recognized(f"fixed in {commit[: shortest[commit]]}")
    # The pull request and its merge commit, as before.
    assert recognized("#6")
    assert recognized(history.merge[:7])
    # The first parent and anything earlier or later is not the fix.
    for commit in (history.pre_fix, history.base, history.later, history.side):
        assert not recognized(commit)
    # A commit that does not exist.
    assert not recognized("0000000deadbeef")


def test_report_scores_each_metric_and_lists_what_it_does_not_count(
    env: Env, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    _index(
        env,
        _issue(ISSUE, events=[_labeled("bug", timedelta(seconds=2)), _closed_by_pr()]),
        _issue(UNLABELLED, labels=("ready",), events=[_closed_by_pr()]),
        _issue(ENHANCEMENT, labels=("enhancement",), events=[_closed_by_pr()]),
        _pull_request(FIX_PR, history.merge),
    )
    _quota(env)
    reproduced = reproduction_verdict()
    runner = _Recorder(
        env,
        [
            # #5 pre-fix: bug (agrees), reproduced and audited.
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(reproduced, audit=AuditStatus.PASSED)),
            # #5 post-fix: bug, names a commit inside the fix pull request.
            (Phase.CLASSIFICATION, succeeded(replace(NO_REPRO, fixed_in=history.fix_first))),
            # #8 pre-fix: duplicate (a misjudgment; no mapped actual label: not counted).
            (
                Phase.CLASSIFICATION,
                succeeded(
                    classification_verdict(
                        primary=Primary.DUPLICATE, duplicate_of=1, needs_reproduction=False
                    )
                ),
            ),
            # #8 post-fix: names another pull request.
            (Phase.CLASSIFICATION, succeeded(replace(NO_REPRO, fixed_in="#60"))),
            # #9 pre-fix: bug against enhancement; reproduction audit failed.
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, audit_failed(reproduced)),
            # #9 post-fix: proposal, which maps to enhancement.
            (
                Phase.CLASSIFICATION,
                succeeded(
                    classification_verdict(primary=Primary.PROPOSAL, needs_reproduction=False)
                ),
            ),
        ],
    )
    (env.profiles / "widgets.yaml").write_text(
        (env.profiles / "widgets.yaml")
        .read_text()
        .replace("proposal: null", "proposal: enhancement")
    )
    service = _start(env, runner)
    for number in (ISSUE, UNLABELLED, ENHANCEMENT):
        service.queue_replay(TARGET, number)
    env.step()
    with serve_http(env.github) as url:
        config = write_config(env, url)
        assert main(["--config", str(config), "replay", "report"]) == 0
    out = capsys.readouterr().out

    assert "samples: 3 selected, 3 runnable, 0 excluded" in out
    # Pre-fix only: #5 agrees, #9 (bug against enhancement) disagrees, #8 is not counted.
    assert "Classification agreement (pre-fix only): 1/2 (50.0%)" in out
    assert "post-fix runs see the fix" in out
    assert out.count("not scored for agreement (post-fix)") == 3
    assert "Classification proposal -> label enhancement: not scored for agreement" in out
    assert f"not counted (no label a Classification maps to): #{UNLABELLED}" in out
    assert "issue template" in out
    assert "pre-fix duplicate misjudgments: 1 of 3" in out
    assert 'post-fix "fixed" recognition: 1/3 (33.3%)' in out
    assert "reproduction confirmed (reference only): 1/2 (50.0%); platform_unavailable: 0" in out
    assert "labels: bug [at filing]" in out
    assert "by reporter;" in out
    assert "fixed_in '#60': not recognized" in out
    assert "source: restricted clone" in out
    assert out.count("no remote") == 6
    _assert_no_github_write_or_draft(env)


def test_replay_run_cli_reports_the_gate_that_holds_its_jobs(
    env: Env, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    _standard_index(env, history)
    usage = Path(__file__).parent / "fixtures" / "agy" / "auth-sign-in-usage"
    command = [sys.executable, "-m", "kibitzbot.testing.fake_agy", "--recording", str(usage)]
    extra = f"[quota]\nagy_home = 'quota-home'\nagy_command = {command!r}\n".replace("'", '"')
    (env.tmp / "quota-home").mkdir()
    with serve_http(env.github) as url:
        config = write_config(env, url, script=SCRIPT, extra=extra)
        assert main(["--config", str(config), "replay", "run", TARGET, str(ISSUE)]) == 0
    out = capsys.readouterr().out

    assert f"#{ISSUE}: fix PR #{FIX_PR}; pre-fix {history.pre_fix}, post-fix {history.merge}" in out
    assert "pre-fix: queued" in out
    assert "held by the Quota reserve (R 0.60; reading " in out
    assert "    gemini-weekly: unknown left, needs " in out
    assert env.github.writes == []


# Candidate profiles ----------------------------------------------------------------------


CANDIDATE_HINTS = "Run the candidate's tests with python3."


@pytest.fixture
def trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The candidate files a test creates count as root's."""
    monkeypatch.setattr(candidates, "TRUSTED_OWNER", os.getuid())


def _candidate_dir(
    env: Env,
    *,
    hints: str = CANDIDATE_HINTS,
    dockerfile: str = "FROM python:3.12-slim\n",
    repo: str = TARGET,
) -> Path:
    """A candidate directory for ``TARGET`` (spelled ``repo``), laid out like
    ``profiles_dir`` and nothing in it group or other writable. Unlike the deployed profile,
    it labels ``proposal`` as ``enhancement`` and builds its Exec image from
    ``images/widgets/``."""
    root = env.tmp / "candidate"
    (root / "example").mkdir(parents=True, exist_ok=True)
    (root / "images" / "widgets").mkdir(parents=True, exist_ok=True)
    (root / "images" / "widgets" / "Dockerfile").write_text(dockerfile)
    (root / "example" / "widgets.yaml").write_text(
        profile_yaml(repo, extra=f"build_hints: {hints!r}\n")
        .replace("proposal: null", "proposal: enhancement")
        .replace("exec_image: python:3.12-slim", "exec_image: widgets")
    )
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return root.resolve()


def _writable(path: Path, bits: int) -> str:
    path.chmod(stat.S_IMODE(path.stat().st_mode) | bits)
    return f"{path}: must be owned by root and not writable by group or others"


def _not_roots(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(candidates, "TRUSTED_OWNER", os.getuid() + 1)
    return f"{root}: must be owned by root and not writable by group or others"


def _linked(root: Path) -> str:
    dockerfile = root / "images" / "widgets" / "Dockerfile"
    elsewhere = root.parent / "elsewhere"
    elsewhere.write_text("FROM python:3.12-slim\n")
    dockerfile.unlink()
    dockerfile.symlink_to(elsewhere)
    return f"{dockerfile}: a symbolic link"


def _unknown_label(root: Path) -> str:
    profile = root / "example" / "widgets.yaml"
    profile.write_text(profile.read_text().replace("bug: bug", "bug: kind/bug"))
    return f"{profile}: labels missing from repository: kind/bug"


def _symlinked(root: Path) -> str:
    real = root.parent / "candidate-real"
    root.rename(real)
    root.symlink_to(real)
    return f"{root}: a symbolic link"


def _undecodable_allowlist(root: Path) -> str:
    allowlist = root / "images" / "widgets" / images.EGRESS_FILE
    allowlist.write_bytes(b"\xff\n")
    return f"{allowlist}: cannot read"


def _unreadable_image_file(root: Path) -> str:
    dockerfile = root / "images" / "widgets" / "Dockerfile"
    dockerfile.chmod(0o000)
    return f"{dockerfile}: Permission denied"


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(lambda root, _: _not_roots(root, _), id="not-owned-by-root"),
        pytest.param(
            lambda root, _: _writable(root / "example" / "widgets.yaml", 0o020),
            id="group-writable-profile",
        ),
        pytest.param(lambda root, _: _writable(root / "example", 0o002), id="other-writable-dir"),
        pytest.param(
            lambda root, _: _writable(root / "images" / "widgets" / "Dockerfile", 0o002),
            id="other-writable-image-file",
        ),
        pytest.param(lambda root, _: _linked(root), id="symlink-in-image"),
        pytest.param(lambda root, _: _symlinked(root), id="candidate-dir-is-a-symlink"),
        pytest.param(lambda root, _: _undecodable_allowlist(root), id="undecodable-allowlist"),
        pytest.param(
            lambda root, _: _unreadable_image_file(root),
            id="unreadable-image-file",
            marks=pytest.mark.skipif(
                os.geteuid() == 0, reason="root reads a file whatever its mode"
            ),
        ),
        pytest.param(lambda root, _: _unknown_label(root), id="label-not-in-repository"),
    ],
)
def test_replay_run_refuses_a_candidate_it_cannot_use_and_names_the_path(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, spoil: Any
) -> None:
    root = _candidate_dir(env)
    expected = spoil(root, monkeypatch)
    with serve_http(env.github) as url:
        config = write_config(env, url, script=SCRIPT)
        code = main(
            ["--config", str(config), "replay", "run", TARGET, str(ISSUE), "--candidate", str(root)]
        )

    assert code == 1
    assert expected in capsys.readouterr().err
    assert Store(env.db).jobs(JobStatus.QUEUED) == []


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize("loaded", [True, False], ids=["loaded-repository", "unloaded-repository"])
def test_candidate_jobs_run_with_the_snapshot_taken_when_they_were_queued(
    env: Env, history: History, loaded: bool
) -> None:
    _standard_index(env, history)
    _quota(env)
    if not loaded:
        (env.profiles / "widgets.yaml").unlink()
    runner = FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 2)
    service = _start(env, runner)
    root = _candidate_dir(env)
    queued_bytes = (root / "example" / "widgets.yaml").read_bytes()
    candidate = service.load_candidate(root, TARGET)
    _, jobs = service.queue_replay(TARGET, ISSUE, candidate=candidate)
    _candidate_dir(env, hints="Edited after the jobs were queued.")

    env.step()

    assert [env.store.job(j).result for j in jobs] == ["classified: bug"] * 2
    used = [call.profile for call in runner.calls]
    assert [p.build_hints for p in used] == [CANDIDATE_HINTS] * 2
    assert [p.label_for("proposal") for p in used] == ["enhancement"] * 2
    digest = images.content_digest(root / "images" / "widgets")
    assert [call.ctx.exec_images for call in runner.calls] == [ExecImages(root, digest)] * 2
    for job in jobs:
        snapshot = env.store.replay_job(job).candidate
        assert snapshot is not None
        assert snapshot.profile == queued_bytes.decode()
        assert snapshot.profile_digest == hashlib.sha256(queued_bytes).hexdigest()
        assert (snapshot.directory, snapshot.image_digest) == (str(root), digest)
    # The deployed profile has neither a sample nor a result of the issue.
    assert env.store.replay_samples(TARGET) == []
    assert score_project(env.store, TARGET, _profile()).jobs == []
    if not loaded:
        with pytest.raises(ValueError, match="no profile"):
            service.queue_replay(TARGET, ISSUE)
    _assert_no_github_write_or_draft(env)


@pytest.mark.usefixtures("trusted")
def test_replay_run_leaves_a_candidate_to_the_running_service(
    env: Env, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    _standard_index(env, history)
    _quota(env)
    (env.profiles / "widgets.yaml").unlink()  # a repository the service has no profile for
    root = _candidate_dir(env)
    profile = root / "example" / "widgets.yaml"
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    with serve_http(env.github) as url:
        config = write_config(env, url, script=SCRIPT)
        with run_lock(load_config(config).lock_file, wait=False):
            code = main(
                [
                    *("--config", str(config), "replay", "run", TARGET, str(ISSUE)),
                    *("--candidate", str(root)),
                ]
            )

    assert code == 0
    out = capsys.readouterr().out
    assert (
        f"candidate profile {profile} (sha256 {digest[:12]}); Exec image definition widgets" in out
    )
    assert "queued; the running serve will execute the jobs" in out

    runner = FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 2)
    _start(env, runner)
    jobs = env.store.jobs(JobStatus.QUEUED)
    assert [env.store.replay_job(j.id).candidate_key[:64] for j in jobs] == [digest] * 2
    env.step()

    assert [env.store.job(j.id).result for j in jobs] == ["classified: bug"] * 2
    assert [call.profile.build_hints for call in runner.calls] == [CANDIDATE_HINTS] * 2


@pytest.mark.usefixtures("trusted")
def test_candidate_and_deployed_results_never_stand_in_for_each_other(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 6)
    service = _start(env, runner)
    candidate = service.load_candidate(_candidate_dir(env), TARGET)
    _, tried = service.queue_replay(TARGET, ISSUE, candidate=candidate)
    env.step()

    # Same issue, same commits: the candidate's successes do not count for the deployed
    # profile, nor the deployed profile's for the candidate.
    _, deployed = service.queue_replay(TARGET, ISSUE)
    assert len(deployed) == 2
    assert set(deployed).isdisjoint(tried)
    env.step()
    # Within each, a success is skipped unless --again.
    assert service.queue_replay(TARGET, ISSUE, candidate=candidate)[1] == []
    assert service.queue_replay(TARGET, ISSUE)[1] == []
    _, again = service.queue_replay(TARGET, ISSUE, candidate=candidate, again=True)
    assert len(again) == 2
    env.step()

    assert len(runner.calls) == 6
    scored = [score.job.id for _, score in score_project(env.store, TARGET, _profile()).jobs]
    assert scored == deployed


@pytest.mark.usefixtures("trusted")
def test_a_candidate_selecting_another_fix_leaves_the_deployed_sample_jobs_and_score_alone(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 4)
    service = _start(env, runner)
    _, deployed = service.queue_replay(TARGET, ISSUE)
    _refixed(env, history)

    candidate = service.load_candidate(_candidate_dir(env), TARGET)
    sample, tried = service.queue_replay(TARGET, ISSUE, candidate=candidate)

    assert sample.fix_pr == OTHER_FIX
    assert [env.store.replay_job(j).commit for j in tried] == [history.merge, history.later]
    kept = env.store.replay_sample(TARGET, ISSUE)
    assert kept is not None
    assert kept.fix_pr == FIX_PR
    assert [env.store.job(j).status for j in deployed] == [JobStatus.QUEUED] * 2

    env.step()

    assert [env.store.job(j).result for j in deployed + tried] == ["classified: bug"] * 4
    project = score_project(env.store, TARGET, _profile())
    assert [score.job.id for _, score in project.jobs] == deployed
    assert [s.number for s in project.evaluated()] == [ISSUE]


@pytest.mark.usefixtures("trusted")
def test_changing_the_candidate_profile_or_image_definition_queues_it_again_without_again(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 4)
    service = _start(env, runner)
    service.queue_replay(
        TARGET, ISSUE, candidate=service.load_candidate(_candidate_dir(env), TARGET)
    )
    env.step()
    unchanged = service.load_candidate(_candidate_dir(env), TARGET)
    assert service.queue_replay(TARGET, ISSUE, candidate=unchanged)[1] == []

    edited = service.load_candidate(_candidate_dir(env, hints="Edited."), TARGET)
    assert len(service.queue_replay(TARGET, ISSUE, candidate=edited)[1]) == 2
    env.step()
    rebuilt = service.load_candidate(
        _candidate_dir(env, hints="Edited.", dockerfile="FROM python:3.13-slim\n"), TARGET
    )

    assert rebuilt.snapshot.profile_digest == edited.snapshot.profile_digest
    assert len(service.queue_replay(TARGET, ISSUE, candidate=rebuilt)[1]) == 2


def _report(env: Env, capsys: pytest.CaptureFixture[str]) -> dict[str, list[str]]:
    """``kibitz replay report`` for ``TARGET``: each section's lines by its title, with any
    lines before the first title under ``""``."""
    with serve_http(env.github) as url:
        config = write_config(env, url)
        assert main(["--config", str(config), "replay", "report", TARGET]) == 0
    lines: list[str] = []
    sections = {"": lines}
    for line in capsys.readouterr().out.splitlines():
        if line.startswith("Replay report: "):
            sections[line] = lines = []
        else:
            lines.append(line)
    if not sections[""]:
        del sections[""]
    return sections


def _candidate_title(root: Path, repo: str = TARGET) -> str:
    profile = hashlib.sha256((root / "example" / "widgets.yaml").read_bytes()).hexdigest()
    image = images.content_digest(root / "images" / "widgets")
    return (
        f"Replay report: {repo} (candidate profile sha256 {profile[:12]},"
        f" Exec image definition sha256 {image[:12]}; not counted toward the stage gate)"
    )


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize(
    "spelling", [TARGET, TARGET.upper()], ids=["same-spelling", "candidate-spells-it-otherwise"]
)
def test_report_scores_the_deployed_profile_without_the_newer_candidate_results(
    env: Env, history: History, capsys: pytest.CaptureFixture[str], spelling: str
) -> None:
    _standard_index(env, history)
    _quota(env)
    question = classification_verdict(primary=Primary.QUESTION, needs_reproduction=False)
    runner = FakePhaseRunner(
        [
            # Deployed profile: bug agrees with the issue's label; post-fix names the fix.
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
            (Phase.CLASSIFICATION, succeeded(replace(NO_REPRO, fixed_in=f"#{FIX_PR}"))),
            # Candidate, later, on the same issue and commits: question disagrees, and the
            # post-fix run names no fix.
            (Phase.CLASSIFICATION, succeeded(question)),
            (Phase.CLASSIFICATION, succeeded(question)),
        ]
    )
    service = _start(env, runner)
    _, deployed = service.queue_replay(TARGET, ISSUE)
    env.step()
    root = _candidate_dir(env, repo=spelling)
    if spelling != TARGET:  # GitHub answers to either spelling; the local remote needs both
        alias = env.remotes / spelling
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(history.origin)
    _, tried = service.queue_replay(TARGET, ISSUE, candidate=service.load_candidate(root, TARGET))
    env.step()
    assert [env.store.replay_job(j).commit for j in tried] == [
        env.store.replay_job(j).commit for j in deployed
    ]

    sections = _report(env, capsys)

    assert list(sections) == [
        f"Replay report: {TARGET} (deployed profile)",
        _candidate_title(root, spelling),
    ]
    gate, candidate = sections.values()
    assert "  samples: 1 selected, 1 runnable, 0 excluded; 1 evaluated on both versions" in gate
    assert "  Classification agreement (pre-fix only): 1/1 (100.0%)" in gate
    assert '  post-fix "fixed" recognition: 1/1 (100.0%)' in gate
    assert not any(f"job {job}:" in line for line in gate for job in tried)
    assert (
        "  samples: 1 selected, 1 runnable, 0 excluded; 1 evaluated on both versions" in candidate
    )
    assert "  Classification agreement (pre-fix only): 0/1 (0.0%)" in candidate
    assert '  post-fix "fixed" recognition: 0/1 (0.0%)' in candidate
    assert [line for line in candidate if " job " in line] == [
        f"    pre-fix  job {tried[0]}: classified: question",
        f"    post-fix job {tried[1]}: classified: question",
    ]


@pytest.mark.usefixtures("trusted")
def test_report_lists_a_candidate_for_a_repository_with_no_deployed_profile(
    env: Env, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    _standard_index(env, history)
    _quota(env)
    (env.profiles / "widgets.yaml").unlink()
    runner = FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 2)
    service = _start(env, runner)
    root = _candidate_dir(env)
    service.queue_replay(TARGET, ISSUE, candidate=service.load_candidate(root, TARGET))
    env.step()

    sections = _report(env, capsys)

    assert list(sections) == [_candidate_title(root)]
    [candidate] = sections.values()
    assert (
        "  samples: 1 selected, 1 runnable, 0 excluded; 1 evaluated on both versions" in candidate
    )
    assert "  Classification agreement (pre-fix only): 1/1 (100.0%)" in candidate


def _change_definition(root: Path) -> str:
    (root / "images" / "widgets" / "Dockerfile").write_text("FROM python:3.13-slim\n")
    return f"{root}/images/widgets changed after the job was queued (sha256 "


def _remove_definition(root: Path) -> str:
    shutil.rmtree(root / "images" / "widgets")
    return f"{root}/images/widgets was removed after the job was queued"


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(_change_definition, id="changed"),
        pytest.param(_remove_definition, id="removed"),
        pytest.param(
            lambda root: _writable(root / "images" / "widgets" / "Dockerfile", 0o020),
            id="no-longer-trusted",
        ),
    ],
)
def test_a_candidate_job_fails_with_the_reason_when_its_image_definition_is_not_as_queued(
    env: Env, history: History, spoil: Any
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = FakePhaseRunner([])
    service = _start(env, runner)
    root = _candidate_dir(env)
    _, jobs = service.queue_replay(TARGET, ISSUE, candidate=service.load_candidate(root, TARGET))
    reason = spoil(root)

    env.step()

    assert runner.calls == []
    for job in jobs:
        result = env.store.job(job).result or ""
        assert result.startswith("failed: classification: candidate Exec image definition")
        assert reason in result


@pytest.mark.usefixtures("trusted")
def test_live_jobs_run_before_queued_candidate_jobs(env: Env, history: History) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = _Recorder(env, [(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 3)
    service = _start(env, runner)
    service.queue_replay(
        TARGET, ISSUE, candidate=service.load_candidate(_candidate_dir(env), TARGET)
    )
    env.github.add_issue(TARGET, 1, title="t", body="b", author="someone")
    env.deliver("issues", issue_opened(TARGET, 1, "someone"))

    env.step()

    assert runner.calls == [
        (1, "live", Phase.CLASSIFICATION),
        (ISSUE, "replay", Phase.CLASSIFICATION),
        (ISSUE, "replay", Phase.CLASSIFICATION),
    ]


class _ExecImagesBackend(_Backend):
    """``_Backend`` noting the Exec image definitions each environment is asked for."""

    def __init__(self, recordings: Sequence[Path]) -> None:
        super().__init__(recordings)
        self.exec_images: list[ExecImages | None] = []

    def open(self, spec: RunSpec) -> _Environment:
        self.exec_images.append(spec.ctx.exec_images)
        return super().open(spec)

    def open_exec(self, spec: RerunSpec) -> _Sandbox:
        self.exec_images.append(spec.exec_images)
        return super().open_exec(spec)


@pytest.mark.usefixtures("trusted")
def test_a_candidate_reproduction_and_its_rerun_use_the_candidate_image_definition(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    recordings = env.tmp / "recordings"
    backend = _ExecImagesBackend(
        [
            _recording(recordings / "pre-c", classification_verdict()),
            _recording(
                recordings / "pre-r",
                reproduction_verdict(
                    commands=(ReproductionCommand(REPRO_COMMAND, 1, "AssertionError: 6.0"),),
                ),
            ),
            _recording(recordings / "post-c", NO_REPRO),
        ]
    )
    runner = ContainerPhaseRunner(
        backend=backend,
        runs_dir=env.tmp / "runs",
        records_dir=env.tmp / "records",
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )
    service = _start(env, runner)
    root = _candidate_dir(env)
    candidate = service.load_candidate(root, TARGET)
    _, (pre, _) = service.queue_replay(TARGET, ISSUE, candidate=candidate)

    env.step()

    assert env.store.job(pre).result == "reproduction: reproduced (audit passed)"
    assert len(backend.sandboxes) == 1
    # Classification, Reproduction, its re-run, then the post-fix Classification.
    assert backend.exec_images == [ExecImages(root, candidate.snapshot.image_digest)] * 4


class _DefinitionEditedBackend(_ExecImagesBackend):
    """The operator edits the candidate's image definition while the Reproduction runs; the
    re-run's Exec container then finds it changed, as ``DockerBackend`` does."""

    def __init__(self, recordings: Sequence[Path], definition: Path) -> None:
        super().__init__(recordings)
        self._definition = definition

    def open(self, spec: RunSpec) -> _Environment:
        environment = super().open(spec)
        if len(self.opened) == 2:  # the Reproduction
            (self._definition / "Dockerfile").write_text("FROM python:3.13-slim\n")
        return environment

    def open_exec(self, spec: RerunSpec) -> _Sandbox:
        assert spec.exec_images is not None
        if images.content_digest(self._definition) != spec.exec_images.digest:
            raise images.DefinitionChanged("the definition is not the recorded one")
        return super().open_exec(spec)


@pytest.mark.usefixtures("trusted")
def test_a_candidate_definition_changed_before_the_rerun_fails_the_job_instead_of_the_audit(
    env: Env, history: History
) -> None:
    _standard_index(env, history)
    _quota(env)
    root = _candidate_dir(env)
    recordings = env.tmp / "recordings"
    backend = _DefinitionEditedBackend(
        [
            _recording(recordings / "pre-c", classification_verdict()),
            _recording(
                recordings / "pre-r",
                reproduction_verdict(
                    commands=(ReproductionCommand(REPRO_COMMAND, 1, "AssertionError: 6.0"),),
                ),
            ),
        ],
        root / "images" / "widgets",
    )
    runner = ContainerPhaseRunner(
        backend=backend,
        runs_dir=env.tmp / "runs",
        records_dir=env.tmp / "records",
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )
    service = _start(env, runner)
    candidate = service.load_candidate(root, TARGET)
    _, (pre, _) = service.queue_replay(TARGET, ISSUE, candidate=candidate)

    env.step()

    assert backend.sandboxes == []
    assert (env.store.job(pre).result or "").startswith(
        f"failed: reproduction: candidate Exec image definition {root}/images/widgets changed"
    )
    # With the definition restored, the failed versions are queued again without --again.
    _candidate_dir(env)
    assert len(service.queue_replay(TARGET, ISSUE, candidate=candidate)[1]) == 2


def _unreadable(definition: Path) -> str:
    definition.chmod(0o000)
    return "Permission denied"


def _undecodable(definition: Path) -> str:
    (definition / images.EGRESS_FILE).write_bytes(b"\xff\n")
    return "can't decode"


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(
            _unreadable,
            id="unreadable",
            marks=pytest.mark.skipif(
                os.geteuid() == 0, reason="root reads a file whatever its mode"
            ),
        ),
        pytest.param(_undecodable, id="undecodable-allowlist"),
    ],
)
def test_a_candidate_job_whose_definition_became_unreadable_fails_and_the_queue_goes_on(
    env: Env, history: History, spoil: Callable[[Path], str]
) -> None:
    _standard_index(env, history)
    _quota(env)
    runner = _Recorder(env, [(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    service = _start(env, runner)
    root = _candidate_dir(env)
    _, jobs = service.queue_replay(TARGET, ISSUE, candidate=service.load_candidate(root, TARGET))
    env.github.add_issue(TARGET, 1, title="t", body="b", author="someone")
    definition = root / "images" / "widgets"
    reason = spoil(definition)
    try:
        env.step()
        # Live work arriving after the failed candidate jobs still runs.
        env.deliver("issues", issue_opened(TARGET, 1, "someone"))
        env.step()
    finally:
        definition.chmod(0o755)

    for job in jobs:
        result = env.store.job(job).result or ""
        assert result.startswith("failed: classification: candidate Exec image definition")
        assert reason in result
    assert runner.calls == [(1, "live", Phase.CLASSIFICATION)]


def _fake_docker(directory: Path) -> tuple[Docker, Path]:
    """A docker client that builds anything and fails every other command. It logs each
    call's arguments, and for a build the Dockerfile of the context it was given, as one
    JSON line."""
    log = directory / "docker.log"
    program = directory / "docker.py"
    program.write_text(
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "entry = {'args': args}\n"
        "if args[0] == 'build':\n"
        "    entry['dockerfile'] = (pathlib.Path(args[-1]) / 'Dockerfile').read_text()\n"
        f"with open({str(log)!r}, 'a') as out:\n"
        "    out.write(json.dumps(entry) + '\\n')\n"
        "sys.exit(0 if args[0] == 'build' else 1)\n"
    )
    script = directory / "docker"
    script.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(program))} "$@"\n'
    )
    script.chmod(0o755)
    return Docker(binary=str(script)), log


def _exec_builds(log: Path) -> list[tuple[str, str]]:
    """Tag and Dockerfile of every Exec image build the fake docker saw."""
    builds = []
    for line in log.read_text().splitlines() if log.exists() else []:
        entry = json.loads(line)
        args = entry["args"]
        tag = args[args.index("--tag") + 1] if args[0] == "build" else ""
        if "-exec-" in tag:
            builds.append((tag, entry["dockerfile"]))
    return builds


@pytest.mark.usefixtures("trusted")
def test_the_backend_builds_a_candidate_exec_image_only_from_its_definition_as_recorded(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _candidate_dir(env)
    deployed = env.profiles / "images" / "widgets"
    deployed.mkdir(parents=True)
    (deployed / "Dockerfile").write_text("FROM busybox\n")
    docker, log = _fake_docker(env.tmp)
    backend = DockerBackend(
        RuntimeConfig(state_dir=env.tmp / "runtime", profiles_dir=env.profiles, docker=docker)
    )
    candidate = candidates.load_candidate(root, TARGET)
    source = ExecImages(root, candidate.snapshot.image_digest)
    run_dir = env.tmp / "run"
    (run_dir / "work").mkdir(parents=True)
    ctx = RunContext.replay(TARGET, "c0ffee", FILED, run_dir, source)
    run = RunSpec("r1", run_dir, env.tmp / "record", ctx, ISSUE, candidate.profile, False)
    rerun = RerunSpec("r1-rerun", run_dir / "work", candidate.profile, source)

    for start in (lambda: backend.open(run), lambda: backend.open_exec(rerun)):
        log.unlink(missing_ok=True)
        with pytest.raises(DockerError):  # the fake daemon starts nothing after building
            start()
        # Built from the candidate's definition as recorded, not the deployed one.
        assert _exec_builds(log) == [
            (
                images.exec_tag("kibitz", "widgets", candidate.snapshot.image_digest),
                "FROM python:3.12-slim\n",
            )
        ]

    (root / "images" / "widgets" / "Dockerfile").write_text("FROM python:3.13-slim\n")
    log.unlink()
    with pytest.raises(images.DefinitionChanged):
        backend.open_exec(rerun)
    assert _exec_builds(log) == []

    # Restored, then removed after it was looked up, while it is being copied.
    _candidate_dir(env)
    copytree = shutil.copytree

    def removed_meanwhile(source: Path, target: Path) -> None:
        shutil.rmtree(source)
        copytree(source, target)

    monkeypatch.setattr(shutil, "copytree", removed_meanwhile)
    with pytest.raises(images.DefinitionChanged):
        backend.open_exec(rerun)
    assert _exec_builds(log) == []

    # A copy failing on the scratch side, with the definition as recorded, is no change to
    # it: the storage error itself comes out (and the re-run counts as a failed audit).
    _candidate_dir(env)

    def scratch_full(source: Path, target: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device", str(target))

    monkeypatch.setattr(shutil, "copytree", scratch_full)
    with pytest.raises(OSError, match="No space left on device"):
        backend.open_exec(rerun)
    assert _exec_builds(log) == []


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize("named", [False, True], ids=["built-from-definition", "named-as-is"])
def test_image_pruning_keeps_a_candidate_image_until_its_jobs_are_done(
    env: Env, history: History, named: bool
) -> None:
    _standard_index(env, history)
    _quota(env)
    service = _start(env, FakePhaseRunner([(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 2))
    root = _candidate_dir(env)
    if named:
        # An image the bot built earlier, named by its tag: used as is, no definition.
        profile = root / "example" / "widgets.yaml"
        profile.write_text(
            profile.read_text().replace(
                "exec_image: widgets", "exec_image: kibitz-exec-widgets:111111111111"
            )
        )
    candidate = service.load_candidate(root, TARGET)
    service.queue_replay(TARGET, ISSUE, candidate=candidate)
    digest = candidate.snapshot.image_digest
    assert (digest is None) == named
    tag = (
        "kibitz-exec-widgets:111111111111"
        if digest is None
        else images.exec_tag("kibitz", "widgets", digest)
    )
    old = "kibitz-exec-widgets:000000000000"
    stored = FakeImages([tag, old])
    backend = DockerBackend(
        RuntimeConfig(state_dir=env.tmp / "runtime", profiles_dir=env.profiles),
        retained_images=lambda: candidates.retained_images(env.store, "kibitz"),
    )
    pruner = ImagePruner(stored, "label", env.tmp / "stamp.json", timedelta(days=1), env.clock)

    assert pruner.maybe_prune(backend.current_images()) == [old]

    env.step()  # the candidate's jobs finish
    env.clock.advance(timedelta(days=1))

    assert pruner.maybe_prune(backend.current_images()) == [tag]


def test_samples_stored_before_candidate_profiles_stay_the_deployed_profiles(
    tmp_path: Path,
) -> None:
    db = tmp_path / "kibitz.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE replay_samples (
                repo TEXT NOT NULL COLLATE NOCASE, number INTEGER NOT NULL,
                title TEXT NOT NULL, body TEXT, author TEXT NOT NULL,
                created_at TEXT NOT NULL, labels TEXT NOT NULL, filed_labels TEXT NOT NULL,
                fix_pr INTEGER, merge_commit TEXT, pre_fix_commit TEXT, excluded TEXT,
                selected_at TEXT NOT NULL, PRIMARY KEY (repo, number)
            );
            """
        )
        conn.execute(
            "INSERT INTO replay_samples VALUES (?, ?, 't', 'b', 'reporter', ?, '[]', '[]',"
            " ?, 'merge', 'pre', NULL, ?)",
            (TARGET, ISSUE, FILED.isoformat(), FIX_PR, FIXED.isoformat()),
        )
    conn.close()

    store = Store(db)
    sample = store.replay_sample(TARGET, ISSUE)
    assert sample is not None
    assert (sample.candidate, sample.fix_pr, sample.merge_commit) == ("", FIX_PR, "merge")
    store.save_replay_sample(replace(sample, candidate="candidate:-", fix_pr=OTHER_FIX))

    reopened = Store(db)
    assert [s.fix_pr for s in reopened.replay_samples(TARGET)] == [FIX_PR]
    candidate_sample = reopened.replay_sample(TARGET, ISSUE, "candidate:-")
    assert isinstance(candidate_sample, ReplaySample)
    assert candidate_sample.fix_pr == OTHER_FIX
