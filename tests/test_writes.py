"""GitHub writes: the write-stage gate, the runtime override, 👀 on receipt, labels, reopen.

Each test drives the service from signed webhooks (and the ``kibitz`` CLI for the override)
with scripted phase outcomes, then asserts the requests fake GitHub received, the Drafts
and the issue state.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing

import httpx
import pytest

from conftest import TARGET, Env, shadow_after_the_labels, write_config
from kibitzbot.cli import main
from kibitzbot.phases import Phase
from kibitzbot.profile import WriteStage
from kibitzbot.store import JobStatus, Store
from kibitzbot.testing.fake_github import RecordedWrite
from kibitzbot.testing.fake_runner import (
    classification_verdict,
    reproduction_verdict,
    succeeded,
)
from kibitzbot.testing.webhooks import issue_reopened
from kibitzbot.verdict import Primary, ReproductionOutcome

DUPLICATE = classification_verdict(
    primary=Primary.DUPLICATE, duplicate_of=12, needs_reproduction=False
)
ALL_OPS = ["reaction", "labels", "comment", "close"]


def op_of(write: RecordedWrite) -> str:
    if write.method == "PATCH":
        return "close"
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
    words["Close"] = "close"
    ops = re.findall(r"^\d+\. ((?:Add|Remove|Comment|Close) .+?):?$", posts[-1], re.MULTILINE)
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
    env.deliver("issues", issue_reopened(TARGET, 1, "maint"))
    env.step()

    # Triaged from scratch: a new Classification in a new session; the close is refused.
    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION] * 2
    assert env.runner.calls[1].session_ref.conversation_id is None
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
