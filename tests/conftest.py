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

import httpx
import pytest

from kibitzbot.alerts import Alerter, RecordingAlerter
from kibitzbot.clone_pool import ClonePool
from kibitzbot.github import GitHubApp
from kibitzbot.phases import Phase
from kibitzbot.profile import WriteStage
from kibitzbot.quota import QuotaReader
from kibitzbot.quota_guard import READ_INTERVAL
from kibitzbot.render import DEFAULT_EXPLANATION_LIMIT
from kibitzbot.retention import RetentionSweeper
from kibitzbot.runner import PhaseOutcome, PhaseRunner
from kibitzbot.service import Orchestrator, ProjectRegistry, WebhookReceiver
from kibitzbot.store import Store
from kibitzbot.testing.fake_github import DEFAULT_LABELS, FakeGitHub, generate_app_key
from kibitzbot.testing.fake_runner import FakePhaseRunner
from kibitzbot.testing.repos import make_bare_repo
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


def profile_yaml(
    repo: str, platforms: str = "[linux]", extra: str = "", *, stage: str = "shadow"
) -> str:
    return (
        f"repo: {repo}\nexec_image: python:3.12-slim\nreproduction_platforms: {platforms}\n"
        f"write_stage: {stage}\n{LABEL_MAP}{extra}"
    )


def write_config(
    env: Env,
    api_url: str,
    *,
    script: str = "[]\n",
    extra: str = "",
    public_read_installation: int | None = None,
) -> Path:
    """A ``kibitz.toml`` for the CLI over ``env``'s database and profiles; ``extra`` adds
    top-level settings, ``script`` is the fake runner's script and
    ``public_read_installation`` sets ``[github] public_read_installation``."""
    public_read = (
        f"public_read_installation = {public_read_installation}\n"
        if public_read_installation is not None
        else ""
    )
    (env.tmp / "app.pem").write_text(env.private_key)
    (env.tmp / "webhook-secret").write_text(SECRET.decode() + "\n")
    (env.tmp / "script.yaml").write_text(script)
    config = env.tmp / "kibitz.toml"
    config.write_text(
        f"""\
database = "state/kibitz.db"
profiles_dir = "profiles"
clone_pool = "clones"
clone_remote = "{env.remotes}/{{repo}}"
{extra}
[github]
app_id = {APP_ID}
private_key_file = "app.pem"
webhook_secret_file = "webhook-secret"
api_url = "{api_url}"
{public_read}

[shadow]
repo = "{SHADOW}"
operator = "{OPERATOR}"

[runner]
kind = "fake"
script = "script.yaml"
"""
    )
    return config


def shadow_after_the_labels(env: Env) -> None:
    """Set the runtime override to ``shadow`` once the labels reach the target issue: the
    operator's ``kibitz project stage`` between two writes of one publish."""
    handle = env.github.handle

    def handle_then_lower(request: httpx.Request) -> httpx.Response:
        response = handle(request)
        if request.method == "POST" and request.url.path.endswith("/labels"):
            env.store.set_stage_override(TARGET, WriteStage.SHADOW, env.clock())
        return response

    env.github.handle = handle_then_lower  # type: ignore[method-assign]


@pytest.fixture(scope="session")
def app_key() -> tuple[str, str]:
    return generate_app_key()


@pytest.fixture(scope="session")
def remotes(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Local stand-ins for the GitHub remotes of the profiled test repositories, shared
    read-only by every test (the clone pool only fetches from them)."""
    root = tmp_path_factory.mktemp("remotes")
    for repo in (TARGET, DESKTOP):
        make_bare_repo(root / repo, {"README.md": f"{repo}\n"})
    return root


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
    remotes: Path
    """Where the clone pool fetches from: ``<remotes>/<owner>/<name>``."""
    clock: Clock = field(default_factory=Clock)
    runner: FakePhaseRunner = field(default_factory=lambda: FakePhaseRunner([]))
    alerter: RecordingAlerter = field(default_factory=RecordingAlerter)
    """Shared by every service ``start`` builds, so alerts survive a restart."""
    orchestrator: Orchestrator | None = None
    app: GitHubApp | None = None
    """The GitHub client of the service ``start`` built last."""
    receiver: WebhookReceiver | None = None
    quota: QuotaReader | None = None
    """Quota reader of every service ``start`` builds; ``None`` reads no quota."""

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
        explanation_limit: int = DEFAULT_EXPLANATION_LIMIT,
        alerter: Alerter | None = None,
        retention: RetentionSweeper | None = None,
        public_read_installation: int | None = None,
        quota_interval: timedelta = READ_INTERVAL,
    ) -> Orchestrator:
        """A fresh service over the same database, its runner replaying ``script``;
        ``quota_interval`` is how old a quota reading may be before it is read anew."""
        store = Store(self.db)
        app = GitHubApp(
            APP_ID,
            self.private_key,
            transport=self.github.transport(),
            clock=self.clock,
            installation_lookup=store.installation_for,
            public_read_installation=public_read_installation,
        )
        self.app = app
        self.runner = FakePhaseRunner(script)
        self.orchestrator = Orchestrator(
            store,
            app,
            ProjectRegistry(self.profiles, app),
            runner or self.runner,
            shadow_repo=SHADOW,
            operator=OPERATOR,
            app_slug="kibitzbot",
            clones=ClonePool(
                self.tmp / "clones", f"{self.remotes}/{{repo}}", app.installation_token
            ),
            clock=self.clock,
            alerter=alerter or self.alerter,
            explanation_limit=explanation_limit,
            quota=self.quota,
            quota_interval=quota_interval,
            retention=retention,
        )
        self.receiver = WebhookReceiver(store, SECRET, self.clock, lambda: None)
        return self.orchestrator

    def set_profile(self, *, stage: str, extra: str = "", repo: str = TARGET) -> None:
        """Rewrite the target's profile; takes effect at the next ``start``."""
        path = self.profiles / ("widgets.yaml" if repo == TARGET else "desktop.yaml")
        platforms = "[linux]" if repo == TARGET else "[windows, macos]"
        path.write_text(profile_yaml(repo, platforms, extra, stage=stage))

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
def env(tmp_path: Path, app_key: tuple[str, str], remotes: Path) -> Env:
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
    result = Env(tmp_path, github, private, remotes)
    github.clock = result.clock
    result.start()
    return result
