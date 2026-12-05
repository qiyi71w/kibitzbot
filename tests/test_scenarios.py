"""End-to-end scenarios over the in-process service (``kibitzbot.testing.scenario``): signed
webhooks in, the requests fake GitHub received and the comments it holds out."""

from __future__ import annotations

from pathlib import Path

from kibitzbot.phases import Phase
from kibitzbot.store import JobKind, JobStatus
from kibitzbot.testing.fake_runner import classification_verdict
from kibitzbot.testing.scenario import ORIGINAL, REPO, REPORTER, Scenario, script_entry
from kibitzbot.testing.webhooks import issue_reopened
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
