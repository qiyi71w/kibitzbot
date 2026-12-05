"""End-to-end scenarios over the service (``kibitzbot.testing.scenario``): signed webhooks in,
the requests fake GitHub received and the comments it holds out."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kibitzbot.cli import main
from kibitzbot.config import load_config
from kibitzbot.phases import Phase
from kibitzbot.replay import candidate as candidates
from kibitzbot.service import RunLockBusy, run_lock
from kibitzbot.store import JobKind, JobStatus
from kibitzbot.testing.fake_runner import classification_verdict
from kibitzbot.testing.scenario import (
    FIXED,
    NEW_REPO,
    ORIGINAL,
    REPO,
    REPORTER,
    Scenario,
    script_entry,
)
from kibitzbot.testing.webhooks import issue_opened, issue_reopened
from kibitzbot.verdict import Primary

DUPLICATE = classification_verdict(
    primary=Primary.DUPLICATE, duplicate_of=ORIGINAL, needs_reproduction=False
)
WILL_REOPEN = (
    "If this is not a duplicate, reply with what differs and the issue will be reopened"
    " for another look."
)
ASKS_WHAT_DIFFERS = "If this is not a duplicate, reply with what differs."


def test_reporter_reply_reopens_a_duplicate_kibitzbot_closed(tmp_path: Path) -> None:
    scenario = Scenario.create(tmp_path, stage="publish")
    service = scenario.start([script_entry(Phase.CLASSIFICATION, DUPLICATE)] * 2)
    assert service.index is not None
    assert ORIGINAL in service.index.store.numbers(REPO)

    assert scenario.open_issue(1, title="Parser rejects my file", body="Same crash.") == 202
    scenario.step()

    issue = scenario.github.issues_of(REPO)[1]
    assert (issue["state"], issue["state_reason"]) == ("closed", "duplicate")
    [closing] = scenario.bot_comments(1)
    assert f"\n{WILL_REOPEN}\n" in closing
    assert service.quota.latest() is not None

    body = "It is not a duplicate: mine fails on load, the other on save."
    assert scenario.comment(1, REPORTER, body) == 202
    scenario.step()

    assert scenario.github.issues_of(REPO)[1]["state"] == "open"
    states = [w.body["state"] for w in scenario.github.writes_to(REPO) if w.method == "PATCH"]
    assert states == ["closed", "open"]
    done = scenario.service.store.jobs(JobStatus.DONE)
    assert [j.kind for j in done].count(JobKind.TRIAGE) == 2
    assert [j.kind for j in done].count(JobKind.REOPEN) == 1
    record = scenario.service.store.get_issue(REPO, 1)
    assert record is not None
    assert record.no_close
    assert record.state.value == "reported"
    closing, again = scenario.bot_comments(1)
    assert f"\n{ASKS_WHAT_DIFFERS}\n" in again
    assert WILL_REOPEN not in again

    # GitHub's webhook for the App's own reopen starts nothing: the script has no more runs.
    scenario.deliver("issues", issue_reopened(REPO, 1, "kibitzbot[bot]"))
    scenario.step()
    assert scenario.service.store.jobs(JobStatus.QUEUED) == []
    assert len(scenario.bot_comments(1)) == 2


def test_a_candidate_smoke_test_runs_in_the_running_service_after_live_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(candidates, "TRUSTED_OWNER", os.getuid())  # the test's files as root's
    scenario = Scenario.create(tmp_path)
    candidate = scenario.prepare_onboarding()
    bug = script_entry(Phase.CLASSIFICATION, classification_verdict(needs_reproduction=False))
    config = str(scenario.config)
    store = scenario.store

    with scenario.serving([bug] * 4):
        with (
            pytest.raises(RunLockBusy),
            run_lock(load_config(scenario.config).lock_file, wait=False),
        ):
            pass
        new_issue = issue_opened(NEW_REPO, 5, REPORTER, title="Count is off", body="Again.")
        assert scenario.deliver("issues", new_issue, delivery_id="onboarding-1") == 202
        scenario.wait_for(lambda: store.event_outcome("onboarding-1") is not None, "routing")
        assert store.event_outcome("onboarding-1") == "ignored: no profile"
        assert main(["--config", config, "index", "sync", NEW_REPO]) == 0

        # The service is busy with live work (issue #1's comment is held) when the candidate
        # is queued, and more live work (#2) arrives after it.
        with scenario.hold("POST", f"/repos/{REPO}/issues/1/comments") as held:
            assert scenario.open_issue(1, title="Parser hangs", body="On every file.") == 202
            held.wait_reached()
            capsys.readouterr()
            replay = ["replay", "run", NEW_REPO, str(FIXED), "--candidate", str(candidate)]
            assert main(["--config", config, *replay]) == 0
            assert "queued; the running serve will execute the jobs" in capsys.readouterr().out
            queued = store.jobs(JobStatus.QUEUED)
            assert [(j.kind, j.repo) for j in queued] == [
                (JobKind.REPLAY_PRE_FIX, NEW_REPO),
                (JobKind.REPLAY_POST_FIX, NEW_REPO),
            ]
            assert scenario.open_issue(2, title="Parser leaks", body="Memory grows.") == 202
        scenario.wait_for(lambda: len(store.jobs(JobStatus.DONE)) == 4, "the queue to empty")

    done = store.jobs(JobStatus.DONE)
    by_start = sorted(done, key=lambda job: min(run.id for run in store.runs_of(job.id)))
    assert [(j.kind, j.repo, j.number) for j in by_start] == [
        (JobKind.TRIAGE, REPO, 1),
        (JobKind.TRIAGE, REPO, 2),
        (JobKind.REPLAY_PRE_FIX, NEW_REPO, FIXED),
        (JobKind.REPLAY_POST_FIX, NEW_REPO, FIXED),
    ]
    assert [j.result for j in by_start[2:]] == ["classified: bug"] * 2
    assert all(store.replay_job(j.id).candidate is not None for j in by_start[2:])
    assert store.get_issue(NEW_REPO, 5) is None
