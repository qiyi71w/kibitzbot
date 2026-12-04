"""Shared harness for Orchestrator tests: fake GitHub, signed deliveries, a restartable service.

``Env.start`` builds an Orchestrator over the test's SQLite file; calling it again models a
process restart (new objects, same database).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from kibitzbot.github import GitHubApp
from kibitzbot.phases import Phase
from kibitzbot.runner import PhaseOutcome, PhaseRunner
from kibitzbot.service import Orchestrator, ProjectRegistry, WebhookReceiver
from kibitzbot.store import Store
from kibitzbot.testing.fake_github import DEFAULT_LABELS, FakeGitHub, generate_app_key
from kibitzbot.testing.fake_runner import FakePhaseRunner
from kibitzbot.testing.webhooks import delivery, issue_opened

APP_ID = "4242"
SECRET = b"synthetic-webhook-secret"
TARGET = "example/widgets"
DESKTOP = "example/desktop"
UNPROFILED = "example/other"
SHADOW = "example/kibitzbot-shadow"
OPERATOR = "operator"
REPORTER = "reporter"

LABEL_MAP = """\
label_map:
  bug: bug
  documentation: documentation
  enhancement: enhancement
  proposal: null
  question: question
  wontfix: wontfix
  invalid: invalid
  duplicate: duplicate
  needs-info: needs-info
"""


def profile_yaml(repo: str, platforms: str = "[linux]", extra: str = "") -> str:
    return (
        f"repo: {repo}\nexec_image: python:3.12-slim\nreproduction_platforms: {platforms}\n"
        f"write_stage: shadow\n{LABEL_MAP}{extra}"
    )


@pytest.fixture(scope="session")
def app_key() -> tuple[str, str]:
    return generate_app_key()


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@dataclass
class Env:
    tmp: Path
    github: FakeGitHub
    private_key: str
    clock: Clock = field(default_factory=Clock)
    runner: FakePhaseRunner = field(default_factory=lambda: FakePhaseRunner([]))
    orchestrator: Orchestrator | None = None
    receiver: WebhookReceiver | None = None

    @property
    def db(self) -> Path:
        return self.tmp / "state" / "kibitz.db"

    @property
    def profiles(self) -> Path:
        return self.tmp / "profiles"

    def start(
        self,
        script: Iterable[tuple[Phase, PhaseOutcome]] = (),
        *,
        runner: PhaseRunner | None = None,
    ) -> Orchestrator:
        """A fresh service over the same database, its runner replaying ``script``."""
        store = Store(self.db)
        app = GitHubApp(
            APP_ID,
            self.private_key,
            transport=self.github.transport(),
            clock=self.clock,
            installation_lookup=store.installation_for,
        )
        self.runner = FakePhaseRunner(script)
        self.orchestrator = Orchestrator(
            store,
            app,
            ProjectRegistry(self.profiles, app),
            runner or self.runner,
            shadow_repo=SHADOW,
            operator=OPERATOR,
            app_slug="kibitzbot",
            clone_pool=self.tmp / "clones",
            clock=self.clock,
        )
        self.receiver = WebhookReceiver(store, SECRET, self.clock, lambda: None)
        return self.orchestrator

    @property
    def store(self) -> Store:
        assert self.orchestrator is not None
        return self.orchestrator.store

    def deliver(
        self, event: str, payload: dict[str, Any], *, delivery_id: str | None = None
    ) -> int:
        assert self.receiver is not None
        headers, body = delivery(event, payload, SECRET, delivery_id=delivery_id)
        return self.receiver.receive(headers, body)[0]

    def step(self) -> None:
        assert self.orchestrator is not None
        self.orchestrator.step()

    def state(self, repo: str, number: int) -> str | None:
        record = self.store.get_issue(repo, number)
        return record.state.value if record else None

    def open_issue(
        self,
        number: int,
        *,
        repo: str = TARGET,
        author: str = REPORTER,
        association: str = "NONE",
        title: str = "Parser rejects valid input",
        body: str = "Steps: run the parser on the attached sample.",
    ) -> int:
        """Create the issue on fake GitHub and deliver its ``issues.opened`` webhook."""
        self.github.add_issue(
            repo, number, title=title, body=body, author=author, association=association
        )
        return self.deliver(
            "issues",
            issue_opened(repo, number, author, association=association, title=title, body=body),
        )

    def target_writes(self) -> list[Any]:
        """Every write request that went anywhere but the shadow repository."""
        return [w for w in self.github.writes if not w.path.startswith(f"/repos/{SHADOW}/")]

    def drafts(self) -> dict[int, dict[str, Any]]:
        return self.github.issues_of(SHADOW)


@pytest.fixture
def env(tmp_path: Path, app_key: tuple[str, str]) -> Env:
    private, public = app_key
    github = FakeGitHub(APP_ID, public)
    github.add_repo(TARGET, 1, labels=(*DEFAULT_LABELS, "needs-info"))
    github.add_repo(DESKTOP, 1, labels=(*DEFAULT_LABELS, "needs-info"))
    github.add_repo(UNPROFILED, 1)
    github.add_repo(SHADOW, 2)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "widgets.yaml").write_text(profile_yaml(TARGET))
    (profiles / "desktop.yaml").write_text(profile_yaml(DESKTOP, "[windows, macos]"))
    result = Env(tmp_path, github, private)
    result.start()
    return result
