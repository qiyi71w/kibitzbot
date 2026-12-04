"""Operator CLI: ``retry`` end to end over HTTP, ``status`` and ``drafts``."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import APP_ID, SHADOW, TARGET, Env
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


def write_config(env: Env, api_url: str) -> Path:
    key = env.tmp / "app.pem"
    key.write_text(env.private_key)
    secret = env.tmp / "webhook-secret"
    secret.write_text("synthetic-webhook-secret\n")
    script = env.tmp / "script.yaml"
    script.write_text(SCRIPT)
    config = env.tmp / "kibitz.toml"
    config.write_text(
        f"""\
database = "state/kibitz.db"
profiles_dir = "profiles"
clone_pool = "clones"

[github]
app_id = {APP_ID}
private_key_file = "app.pem"
webhook_secret_file = "webhook-secret"
api_url = "{api_url}"

[shadow]
repo = "{SHADOW}"
operator = "operator"

[runner]
kind = "fake"
script = "script.yaml"
"""
    )
    return config


def test_retry_runs_the_issue_and_drafts_it(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.github.add_issue(TARGET, 21, title="How to configure?", body="b", author="reporter")
    with serve_http(env.github) as url:
        config = write_config(env, url)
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
        config = write_config(env, url)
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
        config = write_config(env, url)
        code = main(["--config", str(config), "retry", "example/other#1"])

    assert code == 1
    assert "no profile" in capsys.readouterr().err
