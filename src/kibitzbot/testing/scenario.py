"""In-process end-to-end scenario: the service built from a ``kibitz.toml`` the way ``serve``
builds it, against a fake GitHub, without Docker, an agy login or the network.

``Scenario.create(directory)`` lays out what the config names:

- a fake GitHub (``github``) with the target repository, its labels and an earlier issue
  the duplicates point at, and the shadow repository; a throwaway App key pair and the
  webhook secret;
- a local bare repository as the clone pool's remote;
- the profile directory with the target's profile at the given write stage;
- the fake Phase runner's script (``[runner] kind = "fake"``), written by ``start``;
- a recording the fake ``agy`` replays for ``agy usage --json`` (``[quota]``), so every
  quota reading is the one ``set_quota`` chose.

``start`` builds the service with ``build_orchestrator``, its GitHub requests going to the
fake in process, and on the first start reconciles the issue index from the fake, so the
index is built before any event. ``deliver`` signs a webhook and hands it to the service's
receiver; ``step`` runs one pass of the service loop. The clock only moves on ``advance``.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from kibitzbot.config import load_config
from kibitzbot.phases import Phase
from kibitzbot.service import Orchestrator, WebhookReceiver, build_orchestrator
from kibitzbot.testing.fake_agy import fake_agy_command
from kibitzbot.testing.fake_github import DEFAULT_LABELS, FakeGitHub, generate_app_key
from kibitzbot.testing.repos import make_bare_repo
from kibitzbot.testing.webhooks import delivery, issue_comment, issue_opened
from kibitzbot.verdict import Verdict

REPO = "scenario/widgets"
SHADOW = "scenario/kibitzbot-shadow"
OPERATOR = "scenario-operator"
REPORTER = "scenario-reporter"
APP_ID = "5150"
APP_SLUG = "kibitzbot"
ORIGINAL = 12
"""The earlier, closed issue in the target repository (and the index)."""
START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

_LABELS = (*DEFAULT_LABELS, "needs-info")
_LABEL_MAP = {
    "bug": "bug",
    "documentation": "documentation",
    "enhancement": "enhancement",
    "proposal": None,
    "question": "question",
    "wontfix": "wontfix",
    "invalid": "invalid",
    "duplicate": "duplicate",
    "needs-info": "needs-info",
}


class Clock:
    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def script_entry(phase: Phase, verdict: Verdict) -> dict[str, Any]:
    """One fake runner script entry: ``phase`` succeeds with ``verdict``."""
    return {"phase": phase.value, "verdict": json.loads(json.dumps(dataclasses.asdict(verdict)))}


@dataclass
class Scenario:
    directory: Path
    github: FakeGitHub
    secret: bytes
    clock: Clock = field(default_factory=Clock)
    orchestrator: Orchestrator | None = None
    receiver: WebhookReceiver | None = None

    @classmethod
    def create(cls, directory: Path, *, stage: str = "publish") -> Scenario:
        private, public = generate_app_key()
        github = FakeGitHub(APP_ID, public)
        github.add_repo(REPO, 1, labels=_LABELS)
        github.add_repo(SHADOW, 2)
        secret = b"scenario-webhook-secret"
        scenario = cls(directory, github, secret)
        github.clock = scenario.clock
        github.put_item(
            REPO,
            {
                "number": ORIGINAL,
                "title": "Parser rejects valid input",
                "body": "The parser fails on the attached sample.",
                "state": "closed",
                "state_reason": "completed",
                "user": {"login": "earlier-reporter", "type": "User"},
                "author_association": "NONE",
                "created_at": "2026-11-01T08:00:00Z",
                "updated_at": "2026-11-02T08:00:00Z",
                "closed_at": "2026-11-02T08:00:00Z",
                "labels": [{"name": "bug"}],
            },
            thread={
                "body": "The parser fails on the attached sample.",
                "lastEditedAt": None,
                "userContentEdits": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            },
        )
        make_bare_repo(directory / "remotes" / REPO, {"README.md": "widgets\n"})
        (directory / "app.pem").write_text(private)
        (directory / "webhook-secret").write_text(secret.decode() + "\n")
        (directory / "profiles").mkdir()
        scenario.set_stage(stage)
        recording = directory / "agy-usage"
        recording.mkdir()
        (recording / "meta.json").write_text('{"exit_code": 0}')
        (recording / "stderr").write_text("")
        (directory / "agy-home").mkdir()
        scenario.set_quota(0.9, 0.9)
        command = json.dumps(list(fake_agy_command(recording)))
        (directory / "kibitz.toml").write_text(
            f"""\
database = "state/kibitz.db"
profiles_dir = "profiles"
clone_pool = "clones"
clone_remote = "{directory / "remotes"}/{{repo}}"

[github]
app_id = {APP_ID}
app_slug = "{APP_SLUG}"
private_key_file = "app.pem"
webhook_secret_file = "webhook-secret"

[shadow]
repo = "{SHADOW}"
operator = "{OPERATOR}"

[runner]
kind = "fake"
script = "script.yaml"

[quota]
agy_home = "agy-home"
agy_command = {command}
"""
        )
        return scenario

    @property
    def config(self) -> Path:
        return self.directory / "kibitz.toml"

    def set_stage(self, stage: str) -> None:
        """Write the target's profile at ``stage``; takes effect at the next ``start``."""
        profile = {
            "repo": REPO,
            "exec_image": "python:3.12-slim",
            "reproduction_platforms": ["linux"],
            "write_stage": stage,
            "label_map": _LABEL_MAP,
        }
        (self.directory / "profiles" / "widgets.yaml").write_text(yaml.safe_dump(profile))

    def set_quota(self, weekly: float, five_hour: float) -> None:
        """What every quota reading from now on returns; the pools reset a full window after
        the current time."""
        now = self.clock.now
        buckets = [
            ("gemini-weekly", weekly, now + timedelta(days=7)),
            ("gemini-5h", five_hour, now + timedelta(hours=5)),
        ]
        usage = {
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "buckets": [
                                {"id": i, "remaining_fraction": f, "reset_time": r.isoformat()}
                                for i, f, r in buckets
                            ]
                        }
                    ]
                },
            }
        }
        (self.directory / "agy-usage" / "stdout").write_text(json.dumps(usage))

    def start(self, script: Iterable[dict[str, Any]]) -> Orchestrator:
        """The service over the scenario's database (again: a restart), its runner replaying
        ``script`` (``script_entry`` values)."""
        (self.directory / "script.yaml").write_text(yaml.safe_dump(list(script)))
        first = self.orchestrator is None
        orchestrator = build_orchestrator(
            load_config(self.config), transport=self.github.transport(), clock=self.clock
        )
        if first and orchestrator.index is not None:
            orchestrator.index.reconcile(REPO)
        self.orchestrator = orchestrator
        self.receiver = WebhookReceiver(orchestrator.store, self.secret, self.clock, lambda: None)
        return orchestrator

    @property
    def service(self) -> Orchestrator:
        if self.orchestrator is None:
            raise RuntimeError("the scenario's service is not started")
        return self.orchestrator

    def deliver(self, event: str, payload: dict[str, Any]) -> int:
        """Sign and deliver a webhook; returns the HTTP status the service answered."""
        if self.receiver is None:
            raise RuntimeError("the scenario's service is not started")
        headers, body = delivery(event, payload, self.secret)
        return self.receiver.receive(headers, body)[0]

    def step(self) -> None:
        self.service.step()

    def open_issue(self, number: int, *, title: str, body: str) -> int:
        """The Reporter opens an issue: on fake GitHub, then its webhook."""
        self.github.add_issue(REPO, number, title=title, body=body, author=REPORTER)
        return self.deliver("issues", issue_opened(REPO, number, REPORTER, title=title, body=body))

    def comment(self, number: int, author: str, body: str) -> int:
        """``author`` comments on the issue: on fake GitHub, then its webhook, which carries
        the issue as GitHub has it (author and state)."""
        added = self.github.add_comment(REPO, number, author=author, body=body)
        issue = self.github.issues_of(REPO)[number]
        payload = issue_comment(
            REPO,
            number,
            author,
            body,
            issue_author=issue["user"]["login"],
            issue_state=issue["state"],
            comment_id=added["id"],
        )
        return self.deliver("issue_comment", payload)

    def bot_comments(self, number: int) -> list[str]:
        return [
            c["body"] for c in self.github.comments_of(REPO, number) if c["user"]["type"] == "Bot"
        ]
