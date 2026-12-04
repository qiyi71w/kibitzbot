"""Draft content and Draft reviews from the shadow repository."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import httpx
import pytest

from conftest import OPERATOR, SHADOW, TARGET, Env
from kibitzbot.context import RunContext
from kibitzbot.issue import Issue
from kibitzbot.phases import Phase
from kibitzbot.profile import ProjectProfile
from kibitzbot.runner import PhaseOutcome, SessionRef
from kibitzbot.store import ReviewDecision, Store
from kibitzbot.testing.fake_runner import FakePhaseRunner, classification_verdict, succeeded
from kibitzbot.testing.webhooks import issue_comment
from test_workflow import ProcessDied

HOSTILE = "@maintainer see #12, example/other#3 and https://example.com/x ``` @everyone"


def outside_code(markdown: str) -> str:
    """The Draft text GitHub would scan for mentions and references."""
    without_blocks = re.sub(r"^(`{3,})[^\n]*\n.*?\n\1$", "", markdown, flags=re.DOTALL | re.M)
    return re.sub(r"(`+).*?\1", "", without_blocks)


def make_draft(env: Env) -> str:
    verdict = classification_verdict(needs_reproduction=False, explanation=HOSTILE)
    env.start([(Phase.CLASSIFICATION, succeeded(verdict))])
    env.open_issue(7, title=f"Crash {HOSTILE}", body=HOSTILE)
    env.step()
    return env.drafts()[1]["body"]


def test_draft_cites_the_issue_as_plain_text_without_mentions_or_links(env: Env) -> None:
    body = make_draft(env)
    draft = env.drafts()[1]

    assert draft["title"] == f"Draft: {TARGET} issue 7"
    assert f"Original issue: `{TARGET} issue 7`" in body
    assert HOSTILE in body  # kept verbatim, but only inside code
    visible = outside_code(body)
    assert "@" not in visible
    assert not re.search(r"#\d", visible)
    assert "http" not in visible
    assert "#" not in draft["title"]
    assert "@" not in draft["title"]


def review(env: Env, body: str, *, user: str = OPERATOR, comment_id: int = 50) -> None:
    env.deliver(
        "issue_comment",
        issue_comment(SHADOW, 1, user, body, association="OWNER", comment_id=comment_id),
    )
    env.step()


def test_operator_approve_and_withdraw_are_recorded(env: Env) -> None:
    make_draft(env)

    review(env, "可以", comment_id=50)
    assert env.store.drafts()[0].review is ReviewDecision.APPROVE

    review(env, " 撤回\n", comment_id=51)
    assert env.store.drafts()[0].review is ReviewDecision.WITHDRAW


def test_other_comments_and_other_users_are_ignored(env: Env) -> None:
    make_draft(env)

    review(env, "可以", user="someone-else", comment_id=60)
    review(env, "可以吗", comment_id=61)
    review(env, "looks fine", comment_id=62)

    assert env.store.drafts()[0].review is None
    assert env.target_writes() == []


def test_review_only_counts_from_the_shadow_repository(env: Env) -> None:
    make_draft(env)
    env.deliver(
        "issue_comment",
        issue_comment(TARGET, 7, OPERATOR, "可以", association="OWNER", comment_id=70),
    )
    env.step()

    assert env.store.drafts()[0].review is None


def deliver_review(env: Env, body: str, comment_id: int, made: datetime) -> None:
    """The operator's review comment on Draft issue 1, made at ``made``, stored unrouted."""
    env.deliver(
        "issue_comment",
        issue_comment(
            SHADOW,
            1,
            OPERATOR,
            body,
            association="OWNER",
            comment_id=comment_id,
            created_at=made.isoformat(),
        ),
    )


class ReviewDuringRun:
    """Runs the script; the operator approves the Draft's latest post while the run goes
    on, a minute before the run posts its own Draft."""

    def __init__(self, env: Env, script: list) -> None:
        self._env = env
        self._inner = FakePhaseRunner(script)

    def run(
        self,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        session_ref: SessionRef,
    ) -> PhaseOutcome:
        deliver_review(self._env, "可以", 50, self._env.clock.now)
        self._env.clock.advance(timedelta(minutes=1))
        return self._inner.run(ctx, issue, phase, profile, session_ref)


def test_review_routed_after_a_newer_post_stays_with_the_post_it_answered(env: Env) -> None:
    make_draft(env)
    env.clock.advance(timedelta(minutes=1))
    verdict = classification_verdict(needs_reproduction=False)
    orchestrator = env.start(
        runner=ReviewDuringRun(env, [(Phase.CLASSIFICATION, succeeded(verdict))])
    )
    orchestrator.retry(TARGET, 7)
    env.step()  # the run posts its Draft; the review it overlapped is routed after
    env.step()

    [draft] = env.store.drafts()
    assert (draft.posts, draft.review) == (2, None)

    env.clock.advance(timedelta(minutes=1))
    deliver_review(env, "可以", 51, env.clock.now)
    env.step()
    assert env.store.drafts()[0].review is ReviewDecision.APPROVE


def test_reviews_delivered_out_of_order_keep_the_decision_made_last(env: Env) -> None:
    make_draft(env)
    approved = env.clock.now + timedelta(minutes=1)
    env.clock.advance(timedelta(minutes=3))
    deliver_review(env, "撤回", 52, approved + timedelta(minutes=1))
    env.step()
    env.clock.advance(timedelta(minutes=1))
    deliver_review(env, "可以", 51, approved)
    env.step()

    assert env.store.drafts()[0].review is ReviewDecision.WITHDRAW


def test_review_made_while_the_opening_post_was_unrecorded_counts_for_it(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.start([(Phase.CLASSIFICATION, succeeded(classification_verdict(needs_reproduction=False)))])
    env.open_issue(7)
    with monkeypatch.context() as patch:
        patch.setattr(Store, "record_draft_post", ProcessDied.raise_)
        with pytest.raises(ProcessDied):
            env.step()  # GitHub opened the Draft issue; the process died before recording it
    opened = env.clock.now
    env.clock.advance(timedelta(minutes=5))  # down meanwhile; the operator approved

    orchestrator = env.start()
    assert orchestrator.recover() == 1
    env.step()  # the job resumes and records the Draft issue as its opening post
    deliver_review(env, "可以", 50, opened + timedelta(minutes=1))  # redelivered
    env.step()

    [draft] = env.store.drafts()
    assert (draft.posts, draft.review) == (1, ReviewDecision.APPROVE)


def test_reply_to_a_post_not_yet_recorded_counts_for_that_post(env: Env) -> None:
    make_draft(env)
    handle = env.github.handle

    def slow_comment_response(request: httpx.Request) -> httpx.Response:
        response = handle(request)
        if request.method == "POST" and request.url.path == f"/repos/{SHADOW}/issues/1/comments":
            env.clock.advance(timedelta(minutes=1))  # the response takes a minute
        return response

    env.github.handle = slow_comment_response  # type: ignore[method-assign]
    env.clock.advance(timedelta(minutes=1))
    posted = env.clock.now
    verdict = classification_verdict(needs_reproduction=False)
    env.start([(Phase.CLASSIFICATION, succeeded(verdict))]).retry(TARGET, 7)
    env.step()
    deliver_review(env, "可以", 10**6, posted + timedelta(seconds=30))
    env.step()

    [draft] = env.store.drafts()
    assert (draft.posts, draft.review) == (2, ReviewDecision.APPROVE)
