"""Draft content and Draft reviews from the shadow repository."""

from __future__ import annotations

import re

from conftest import OPERATOR, SHADOW, TARGET, Env
from kibitzbot.phases import Phase
from kibitzbot.store import ReviewDecision
from kibitzbot.testing.fake_runner import classification_verdict, succeeded
from kibitzbot.testing.webhooks import issue_comment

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
