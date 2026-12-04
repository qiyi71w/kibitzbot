"""Pre-write secret scan: a secret in any outgoing text blocks every write of the run.

The secrets are synthetic, assembled at run time so the source holds no token-shaped
literal.
"""

from __future__ import annotations

import pytest

from conftest import TARGET, Env
from kibitzbot.alerts import Alert, AlertKind
from kibitzbot.phases import Phase
from kibitzbot.secret_scan import scan
from kibitzbot.testing.fake_runner import classification_verdict, succeeded

FAKE = "FAKE" * 9
SECRETS = {
    "google-oauth-access-token": "ya29." + FAKE,
    "google-oauth-refresh-token": "1//" + FAKE,
    "github-token": "ghs_" + FAKE,
    "github-token (ghp)": "ghp_" + FAKE,
    "github-token (fine-grained)": "github_pat_" + FAKE + "_" + FAKE,
    "private-key": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "kuma-push-url": "https://kuma.example.invalid/api/push/" + FAKE + "?status=up",
}


def pattern(case: str) -> str:
    return case.split(" ")[0]


def run_with_explanation(env: Env, explanation: str, stage: str) -> None:
    env.set_profile(stage=stage)
    verdict = classification_verdict(needs_reproduction=False, explanation=explanation)
    env.start([(Phase.CLASSIFICATION, succeeded(verdict))])
    env.open_issue(1)
    env.step()


def assert_blocked(env: Env, secret: str, found: str) -> None:
    """Nothing but the receipt-time 👀 was written, the run failed and one alert fired."""
    assert [w.path for w in env.target_writes()] in (
        [],
        [f"/repos/{TARGET}/issues/1/reactions"],
    )
    assert env.drafts() == {}
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.state.value == "failed"
    assert found in (record.last_error or "")
    assert secret not in (record.last_error or "")
    [alert] = env.alerter.alerts
    assert alert.kind is AlertKind.WRITES_BLOCKED
    assert found in alert.reason
    assert secret not in alert.reason


@pytest.mark.parametrize("case", list(SECRETS))
@pytest.mark.parametrize("stage", ["shadow", "labels", "comments"])
def test_secret_in_the_comment_blocks_every_write(env: Env, case: str, stage: str) -> None:
    secret = SECRETS[case]
    run_with_explanation(env, f"Your log contains {secret} near the end.", stage)

    assert_blocked(env, secret, pattern(case))


def test_secret_in_the_draft_only_blocks_the_draft(env: Env) -> None:
    secret = SECRETS["github-token"]
    env.start([(Phase.CLASSIFICATION, succeeded(classification_verdict(needs_reproduction=False)))])
    env.open_issue(1, title=f"Crash with token {secret}")
    env.step()

    assert_blocked(env, secret, "github-token in Draft")


def test_secret_free_run_is_not_blocked(env: Env) -> None:
    run_with_explanation(env, "The token in your log was rotated; please retry.", "comments")

    assert env.state(TARGET, 1) == "reported"
    assert env.alerter.alerts == []


@pytest.mark.parametrize(
    "text",
    [
        "refresh_token:1//" + FAKE,
        '{"token":"1//' + FAKE + '"}',
        "refresh_token=1//" + FAKE,
    ],
)
@pytest.mark.parametrize("stage", ["shadow", "comments"])
def test_refresh_token_right_after_its_key_blocks_every_write(
    env: Env, text: str, stage: str
) -> None:
    run_with_explanation(env, f"Your config has {text} in it.", stage)

    assert_blocked(env, FAKE, "google-oauth-refresh-token")


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/v1//" + FAKE,
        "https://example.com//1//" + FAKE,
        "https://example.com/api/1//" + FAKE,
    ],
)
def test_urls_are_not_refresh_tokens(url: str) -> None:
    assert scan(url) == ()


def test_alert_reasons_never_carry_a_secret() -> None:
    secret = SECRETS["kuma-push-url"]
    alert = Alert(AlertKind.WRITES_BLOCKED, f"push to {secret} failed")

    assert secret not in alert.reason
    assert FAKE not in alert.reason
    assert "[redacted kuma-push-url]" in alert.reason
