"""Operator CLI: ``retry`` end to end over HTTP, ``status``, ``drafts`` and the config."""

from __future__ import annotations

import pytest

from conftest import SECRET, SHADOW, TARGET, Env, write_config
from kibitzbot.cli import main
from kibitzbot.config import load_config
from kibitzbot.service import run_lock
from kibitzbot.testing.fake_github import serve_http

SCRIPT = """\
- phase: classification
  verdict:
    primary: question
    rationale: The report asks how to configure the parser.
    duplicate_of: 0
    fixed_in: ""
    priority: none
    needs_reproduction: false
    reproduction_plan: ""
    reply_language: en
    code_refs: [docs/parser.md]
    explanation: The parser options are described in the docs.
    static_findings: ""
"""


def test_retry_runs_the_issue_and_drafts_it(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.github.add_issue(TARGET, 21, title="How to configure?", body="b", author="reporter")
    with serve_http(env.github) as url:
        config = write_config(env, url, script=SCRIPT)
        code = main(["--config", str(config), "retry", f"{TARGET}#21"])

    assert code == 0
    assert f"{TARGET}#21: reported" in capsys.readouterr().out
    [draft] = env.drafts().values()
    assert draft["title"] == f"Draft: {TARGET} issue 21"
    assert "Add labels `question`" in draft["body"]
    assert env.target_writes() == []

    assert main(["--config", str(config), "drafts"]) == 0
    assert f"{TARGET}#21 -> {SHADOW}#1  posts: 1  latest review: unreviewed" in (
        capsys.readouterr().out
    )
    assert main(["--config", str(config), "status"]) == 0
    status = capsys.readouterr().out
    assert f"{TARGET}#21 reported" in status
    assert "queued: 0" in status


def test_retry_leaves_the_run_to_the_process_holding_the_queue(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.github.add_issue(TARGET, 22, title="t", body="b", author="reporter")
    with serve_http(env.github) as url:
        config = write_config(env, url, script=SCRIPT)
        with run_lock(load_config(config).lock_file, wait=False):
            code = main(["--config", str(config), "retry", f"{TARGET}#22"])

    assert code == 0
    assert "queued as job" in capsys.readouterr().out
    assert env.drafts() == {}
    assert main(["--config", str(config), "status"]) == 0
    assert f"{TARGET}#22 queued" in capsys.readouterr().out


def test_retry_refuses_a_repository_without_profile(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    with serve_http(env.github) as url:
        config = write_config(env, url, script=SCRIPT)
        code = main(["--config", str(config), "retry", "example/other#1"])

    assert code == 1
    assert "no profile" in capsys.readouterr().err


def test_explanation_limit_comes_from_the_config(env: Env) -> None:
    env.github.add_issue(TARGET, 23, title="How to configure?", body="b", author="reporter")
    with serve_http(env.github) as url:
        config = write_config(env, url, script=SCRIPT, extra="explanation_limit = 40\n")
        assert main(["--config", str(config), "retry", f"{TARGET}#23"]) == 0

    [draft] = env.drafts().values()
    assert "**Details:**\n\nThe parser options are described in the…\n" in draft["body"]


def test_webhook_set_url_uses_the_secret_the_service_verifies_and_never_prints_it(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "https://hooks.example/webhook/github"
    with serve_http(env.github) as api:
        config = write_config(env, api, script=SCRIPT)
        assert main(["--config", str(config), "webhook", "set-url", url]) == 0

    assert env.github.hook == {
        "url": url,
        "content_type": "json",
        "secret": SECRET.decode(),
        "insecure_ssl": "0",
    }
    out = capsys.readouterr()
    assert out.out == f"webhook: {url} (json)\n"
    assert SECRET.decode() not in out.out + out.err
