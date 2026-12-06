"""Webhook intake: signatures, de-duplication, durability, installations, routing, triggers."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from datetime import timedelta

import httpx

from conftest import DESKTOP, OPERATOR, SECRET, SHADOW, TARGET, UNPROFILED, Env
from kibitzbot.phases import Phase
from kibitzbot.service import make_server
from kibitzbot.testing.fake_runner import classification_verdict, succeeded
from kibitzbot.testing.webhooks import (
    delivery,
    installation,
    installation_repositories,
    issue_comment,
    issue_opened,
)

NO_REPRO = classification_verdict(needs_reproduction=False)


def triage_script(count: int = 1) -> list:
    return [(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * count


def test_signed_delivery_is_accepted_and_triaged(env: Env) -> None:
    env.start(triage_script())

    assert env.open_issue(1) == 202
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert len(env.drafts()) == 1


def test_bad_signature_is_rejected_and_not_stored(env: Env) -> None:
    headers, body = delivery("issues", issue_opened(TARGET, 1, "reporter"), b"wrong-secret")
    assert env.receiver is not None

    status, _ = env.receiver.receive(headers, body)
    env.step()

    assert status == 401
    assert env.store.pending_events() == []
    assert env.state(TARGET, 1) is None


def test_tampered_body_is_rejected(env: Env) -> None:
    headers, body = delivery("issues", issue_opened(TARGET, 1, "reporter"), SECRET)
    assert env.receiver is not None

    status, _ = env.receiver.receive(headers, body.replace(b"reporter", b"intruder"))

    assert status == 401


def test_replayed_delivery_runs_once(env: Env) -> None:
    env.start(triage_script())
    env.github.add_issue(TARGET, 1, title="t", body="b", author="reporter")
    payload = issue_opened(TARGET, 1, "reporter")

    first = env.deliver("issues", payload, delivery_id="same-delivery")
    env.step()
    second = env.deliver("issues", payload, delivery_id="same-delivery")
    env.step()

    assert (first, second) == (202, 200)
    assert len(env.runner.calls) == 1
    assert len(env.drafts()) == 1


def test_event_stored_before_ack_survives_a_crash(env: Env) -> None:
    assert env.open_issue(1) == 202
    # The process dies after acknowledging, before routing the event.
    env.start(triage_script())
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert len(env.drafts()) == 1


def test_installation_events_record_repositories(env: Env) -> None:
    env.deliver("installation", installation("created", 77, "example", [TARGET, SHADOW]))
    env.deliver(
        "installation_repositories",
        installation_repositories(77, "example", added=[UNPROFILED], removed=[SHADOW]),
    )
    env.step()

    assert env.store.installations() == {TARGET: 77, UNPROFILED: 77}

    env.deliver("installation", installation("deleted", 77, "example", []))
    env.step()

    assert env.store.installations() == {}


def test_repository_without_profile_is_ignored(env: Env) -> None:
    env.github.add_issue(UNPROFILED, 1, title="t", body="b", author="reporter")
    env.deliver("issues", issue_opened(UNPROFILED, 1, "reporter"))
    env.step()

    assert env.state(UNPROFILED, 1) is None
    assert env.runner.calls == []
    assert env.github.writes == []


def stored_payloads(env: Env) -> dict[str, str]:
    with closing(sqlite3.connect(env.db)) as conn:
        return dict(conn.execute("SELECT delivery_id, payload FROM events"))


def test_deliveries_for_repositories_without_a_profile_keep_no_payload(env: Env) -> None:
    env.start(triage_script())
    foreign = "stranger/private"
    env.deliver(
        "issues", issue_opened(foreign, 1, "someone", body="private text"), delivery_id="theirs"
    )
    env.deliver(
        "issue_comment", issue_comment(foreign, 1, "someone", "more"), delivery_id="theirs-2"
    )
    env.github.add_issue(TARGET, 1, title="t", body="b", author="reporter")
    env.deliver("issues", issue_opened(TARGET, 1, "reporter"), delivery_id="ours")
    env.step()

    payloads = stored_payloads(env)
    assert (payloads["theirs"], payloads["theirs-2"]) == ("", "")
    assert env.store.event_outcome("theirs") == "ignored: no profile"
    assert "reporter" in payloads["ours"]
    assert env.state(TARGET, 1) == "reported"


def test_installation_by_another_account_keeps_no_payload(env: Env) -> None:
    env.deliver(
        "installation", installation("created", 77, "example", [TARGET, SHADOW]), delivery_id="a"
    )
    env.deliver(
        "installation",
        installation("created", 99, "stranger", ["stranger/private"]),
        delivery_id="b",
    )
    env.step()

    payloads = stored_payloads(env)
    assert payloads["a"] != ""
    assert payloads["b"] == ""
    assert env.store.installations() == {TARGET: 77, SHADOW: 77, "stranger/private": 99}


def test_payloads_an_earlier_release_kept_for_repositories_without_a_profile_go(
    env: Env,
) -> None:
    store = env.store
    for delivery_id, outcome in (("theirs", "ignored: no profile"), ("ours", "triage: new")):
        store.insert_event(delivery_id, "issues", '{"action": "opened"}', env.clock())
        store.finish_event(delivery_id, outcome, env.clock())

    env.start()

    assert stored_payloads(env) == {"theirs": "", "ours": '{"action": "opened"}'}


def test_shadow_repository_events_never_trigger_triage(env: Env) -> None:
    env.github.add_issue(SHADOW, 5, title="t", body="b", author=OPERATOR)
    env.deliver("issues", issue_opened(SHADOW, 5, OPERATOR, association="OWNER"))
    env.deliver(
        "issue_comment", issue_comment(SHADOW, 5, OPERATOR, "@kibitzbot", association="OWNER")
    )
    env.step()

    assert env.state(SHADOW, 5) is None
    assert env.runner.calls == []
    assert env.github.writes == []


def test_maintainer_issue_is_skipped_until_a_maintainer_mentions_the_bot(env: Env) -> None:
    env.start(triage_script())
    env.open_issue(3, author="maint", association="MEMBER")
    env.step()

    assert env.state(TARGET, 3) == "skipped"
    assert env.runner.calls == []

    # A non-Maintainer mention and a Maintainer comment without a mention do nothing.
    env.deliver(
        "issue_comment",
        issue_comment(
            TARGET,
            3,
            "someone",
            "@kibitzbot please",
            issue_author="maint",
            issue_association="MEMBER",
        ),
    )
    env.deliver(
        "issue_comment",
        issue_comment(
            TARGET,
            3,
            "maint",
            "thinking about it",
            association="MEMBER",
            issue_author="maint",
            issue_association="MEMBER",
        ),
    )
    env.step()
    assert env.state(TARGET, 3) == "skipped"

    env.deliver(
        "issue_comment",
        issue_comment(
            TARGET,
            3,
            "maint",
            "@kibitzbot triage this",
            association="MEMBER",
            issue_author="maint",
            issue_association="MEMBER",
        ),
    )
    env.step()

    assert env.state(TARGET, 3) == "reported"
    assert [c.phase for c in env.runner.calls] == [Phase.CLASSIFICATION]


def test_closed_issue_events_are_ignored(env: Env) -> None:
    env.github.add_issue(TARGET, 4, title="t", body="b", author="reporter", state="closed")
    payload = issue_opened(TARGET, 4, "reporter")
    payload["issue"]["state"] = "closed"
    env.deliver("issues", payload)
    env.step()

    assert env.state(TARGET, 4) is None
    assert env.runner.calls == []


def test_new_issues_count_toward_the_hourly_author_limit(env: Env) -> None:
    env.start(triage_script(4))
    for number in (1, 2, 3, 4):
        env.open_issue(number, author="prolific")
    env.step()

    assert [env.state(TARGET, n) for n in (1, 2, 3, 4)] == ["reported"] * 3 + [None]
    assert len(env.drafts()) == 3

    # The window is rolling: an hour after the first three, the author may trigger again.
    env.clock.advance(timedelta(hours=1, seconds=1))
    env.open_issue(5, author="prolific")
    env.step()

    assert env.state(TARGET, 5) == "reported"


def test_maintainers_are_exempt_from_the_author_limit(env: Env) -> None:
    (env.profiles / "widgets.yaml").write_text(
        (env.profiles / "widgets.yaml").read_text() + "triage_maintainer_issues: true\n"
    )
    env.start(triage_script(4))
    for number in (1, 2, 3, 4):
        env.open_issue(number, author="maint", association="COLLABORATOR")
    env.step()

    assert [env.state(TARGET, n) for n in (1, 2, 3, 4)] == ["reported"] * 4


def test_author_limit_is_counted_across_repositories(env: Env) -> None:
    env.start(triage_script(4))
    env.open_issue(1, author="prolific")
    env.open_issue(1, repo=DESKTOP, author="prolific")
    env.open_issue(2, author="prolific")
    env.open_issue(2, repo=DESKTOP, author="prolific")
    env.step()

    assert [env.state(TARGET, 1), env.state(DESKTOP, 1), env.state(TARGET, 2)] == ["reported"] * 3
    assert env.state(DESKTOP, 2) is None
    assert len(env.drafts()) == 3


def test_maintainer_exemption_follows_the_event_repository(env: Env) -> None:
    env.start(triage_script(4))
    for number in (1, 2, 3):
        env.open_issue(number, author="dual")
    # Maintainer of DESKTOP: their issue there is skipped, and their mention triages it
    # even though their global count from TARGET is at the limit.
    env.open_issue(9, repo=DESKTOP, author="dual", association="COLLABORATOR")
    env.step()
    assert env.state(DESKTOP, 9) == "skipped"

    env.deliver(
        "issue_comment",
        issue_comment(
            DESKTOP,
            9,
            "dual",
            "@kibitzbot please triage",
            association="COLLABORATOR",
            issue_author="dual",
            issue_association="COLLABORATOR",
        ),
    )
    env.open_issue(4, author="dual")
    env.step()

    assert env.state(DESKTOP, 9) == "reported"
    assert env.state(TARGET, 4) is None


def test_http_endpoint_only_takes_signed_posts_on_the_webhook_path(env: Env) -> None:
    assert env.receiver is not None
    server = make_server(env.receiver, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        base = f"http://{host}:{port}"
        headers, body = delivery("issues", issue_opened(TARGET, 9, "reporter"), SECRET)
        assert host == "127.0.0.1"
        assert (
            httpx.post(f"{base}/webhook/github", headers=headers, content=body).status_code == 202
        )
        assert httpx.post(f"{base}/other", headers=headers, content=body).status_code == 404
        assert httpx.get(f"{base}/webhook/github").status_code == 405
        bad = {**headers, "X-Hub-Signature-256": "sha256=" + "0" * 64}
        assert httpx.post(f"{base}/webhook/github", headers=bad, content=body).status_code == 401
    finally:
        server.shutdown()
        server.server_close()
    assert len(env.store.pending_events()) == 1
