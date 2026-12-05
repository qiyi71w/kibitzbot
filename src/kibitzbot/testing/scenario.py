"""End-to-end scenario: the service built from a ``kibitz.toml`` the way ``serve`` builds
it, against a fake GitHub, without Docker, an agy login or the network.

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

``serving`` runs ``kibitz serve`` in a process of its own instead, as deployed: it holds the
run lock, takes deliveries over HTTP and reaches the fake over local HTTP, and CLI commands
(``kibitzbot.cli.main``) run on the same config meanwhile. ``prepare_onboarding`` adds a
repository the service has no profile for, with a fixed issue to replay and a candidate
profile directory for it.
"""

from __future__ import annotations

import dataclasses
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import httpx
import yaml

from kibitzbot.config import load_config
from kibitzbot.github import REQUEST_TIMEOUT
from kibitzbot.phases import Phase
from kibitzbot.service import WEBHOOK_PATH, Orchestrator, WebhookReceiver, build_orchestrator
from kibitzbot.store import Store
from kibitzbot.testing.fake_agy import fake_agy_command
from kibitzbot.testing.fake_github import DEFAULT_LABELS, FakeGitHub, generate_app_key, serve_http
from kibitzbot.testing.repos import git, make_bare_repo, make_repo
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
NEW_REPO = "scenario/gadgets"
"""A repository being onboarded: the App is installed on it, the service has no profile."""
FIXED = 3
"""The closed issue in ``NEW_REPO`` that the merged pull request ``FIX_PR`` fixed."""
FIX_PR = 4
START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
PATIENCE = 60.0
"""Seconds to wait for the ``serve`` process (``Scenario.wait_for``, ``Hold``)."""

_SERVE = "import sys; from kibitzbot.cli import main; sys.exit(main(sys.argv[1:]))"
_START_ATTEMPTS = 3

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
    port: int | None = None
    """The ``serve`` process's port while ``serving``: deliveries go there."""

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
        scenario.write_config()
        return scenario

    @property
    def config(self) -> Path:
        return self.directory / "kibitz.toml"

    @property
    def store(self) -> Store:
        """The service's state database."""
        return Store(load_config(self.config).database)

    def write_config(self, *, api_url: str | None = None, port: int | None = None) -> None:
        """The scenario's ``kibitz.toml``; ``api_url`` points GitHub requests at the fake
        over HTTP, ``port`` is where ``serve`` listens, checking the queue only when a
        delivery arrives (the poll interval is an hour)."""
        command = json.dumps(list(fake_agy_command(self.directory / "agy-usage")))
        serve = f"port = {port}\npoll_seconds = 3600\n" if port is not None else ""
        github = f'api_url = "{api_url}"\n' if api_url is not None else ""
        self.config.write_text(
            f"""\
database = "state/kibitz.db"
profiles_dir = "profiles"
clone_pool = "clones"
clone_remote = "{self.directory / "remotes"}/{{repo}}"
{serve}
[github]
app_id = {APP_ID}
app_slug = "{APP_SLUG}"
private_key_file = "app.pem"
webhook_secret_file = "webhook-secret"
{github}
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

    def set_stage(self, stage: str) -> None:
        """Write the target's profile at ``stage``; takes effect at the next ``start``."""
        (self.directory / "profiles" / "widgets.yaml").write_text(_profile(REPO, stage))

    def prepare_onboarding(self) -> Path:
        """``NEW_REPO`` as an operator about to onboard it finds it: on fake GitHub with the
        App installed and the target's labels, ``FIXED`` closed by the merged pull request
        ``FIX_PR``, and that history in its remote. Returns a candidate profile directory for
        it, laid out like ``profiles_dir`` with nothing in it group or other writable (the
        candidate checks also want it owned by root)."""
        remote = self.directory / "remotes" / NEW_REPO
        make_repo(remote, {"count.py": "def count(items):\n    return len(items) + 1\n"}, "base")
        here = ("-C", str(remote))
        git(*here, "checkout", "--quiet", "-b", "fix-count")
        (remote / "count.py").write_text("def count(items):\n    return len(items)\n")
        git(*here, "commit", "--quiet", "--all", "-m", "Fix the count")
        git(*here, "checkout", "--quiet", "main")
        (remote / "README").write_text("gadgets\n")
        git(*here, "add", "README")
        git(*here, "commit", "--quiet", "-m", "docs")
        git(
            *here, "merge", "--quiet", "--no-ff", "-m", f"Merge pull request #{FIX_PR}", "fix-count"
        )
        merge = git(*here, "rev-parse", "HEAD")

        self.github.add_repo(NEW_REPO, 1, labels=_LABELS)
        filed, fixed = "2026-11-03T08:00:00Z", "2026-11-05T08:00:00Z"
        body = "Counting two gadgets gives 3."
        self.github.put_item(
            NEW_REPO,
            {
                "number": FIXED,
                "title": "Gadget count is off by one",
                "body": body,
                "state": "closed",
                "state_reason": "completed",
                "user": {"login": "earlier-reporter", "type": "User"},
                "author_association": "NONE",
                "created_at": filed,
                "updated_at": fixed,
                "closed_at": fixed,
                "labels": [{"name": "bug"}],
            },
            [
                {"event": "labeled", "created_at": filed, "label": {"name": "bug"}},
                {"event": "closed", "created_at": fixed, "commit_id": merge},
            ],
            {
                **_thread(body),
                "timelineItems": {
                    "nodes": [
                        {
                            "__typename": "ClosedEvent",
                            "createdAt": fixed,
                            "stateReason": "COMPLETED",
                            "closer": {
                                "__typename": "PullRequest",
                                "number": FIX_PR,
                                "repository": {"nameWithOwner": NEW_REPO},
                                "mergedAt": fixed,
                                "closedAt": fixed,
                            },
                        }
                    ]
                },
            },
        )
        self.github.put_item(
            NEW_REPO,
            {
                "number": FIX_PR,
                "title": "Fix the gadget count",
                "body": f"Fixes #{FIXED}",
                "state": "closed",
                "state_reason": None,
                "user": {"login": OPERATOR, "type": "User"},
                "author_association": "OWNER",
                "created_at": filed,
                "updated_at": fixed,
                "closed_at": fixed,
                "labels": [],
                "pull_request": {"merged_at": fixed},
            },
            [{"event": "merged", "created_at": fixed, "commit_id": merge}],
            _thread(f"Fixes #{FIXED}"),
        )

        candidate = self.directory / "candidate"
        candidate.mkdir(mode=0o755)
        profile = candidate / "gadgets.yaml"
        profile.write_text(_profile(NEW_REPO, "shadow"))
        profile.chmod(0o644)
        return candidate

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

    def deliver(
        self, event: str, payload: dict[str, Any], *, delivery_id: str | None = None
    ) -> int:
        """Sign and deliver a webhook to the service, the ``serve`` process while ``serving``;
        returns the HTTP status the service answered."""
        headers, body = delivery(event, payload, self.secret, delivery_id=delivery_id)
        if self.port is not None:
            url = f"http://127.0.0.1:{self.port}{WEBHOOK_PATH}"
            return httpx.post(url, headers=headers, content=body).status_code
        if self.receiver is None:
            raise RuntimeError("the scenario's service is not started")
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

    @contextmanager
    def serving(self, script: Iterable[dict[str, Any]]) -> Iterator[None]:
        """Run ``kibitz serve`` on the scenario's config in a process of its own, its runner
        replaying ``script`` (``script_entry`` values), until the block ends (SIGTERM).
        Meanwhile ``deliver`` posts to it and the config points GitHub requests at the fake
        over HTTP, so CLI commands run on the service's config; its log is ``serve.log``."""
        (self.directory / "script.yaml").write_text(yaml.safe_dump(list(script)))
        with serve_http(self.github) as url, (self.directory / "serve.log").open("wb") as log:
            process = self._start_serve(url, log)
            try:
                yield
            finally:
                self.port = None
                _stop(process)

    def _start_serve(self, api_url: str, log: BinaryIO) -> subprocess.Popen[bytes]:
        """``serve`` on a free port, ready once it logs that it listens there, so the
        listener is its own. Should another process take the port between the probe and
        ``serve``'s bind, ``serve`` exits and another port is tried."""
        for _ in range(_START_ATTEMPTS):
            port = _free_port()
            self.write_config(api_url=api_url, port=port)
            process = subprocess.Popen(  # noqa: S603 - this interpreter, fixed arguments
                [sys.executable, "-c", _SERVE, "--config", str(self.config), "serve"],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            listening = f"listening on 127.0.0.1:{port}"

            def started(
                process: subprocess.Popen[bytes] = process, listening: str = listening
            ) -> bool:
                return process.poll() is not None or listening in self._serve_log()

            try:
                self.wait_for(started, "serve to listen")
            except AssertionError:
                _stop(process)
                raise
            if process.poll() is None:
                self.port = port
                return process
            if "Address already in use" not in self._serve_log():
                break
        raise AssertionError(f"serve did not start:\n{self._serve_log()}")

    def wait_for(self, condition: Callable[[], bool], what: str) -> None:
        """Poll ``condition`` until it holds; fails after ``PATIENCE`` with the serve log."""
        deadline = time.monotonic() + PATIENCE
        while not condition():
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"timed out waiting for {what}; serve.log:\n{self._serve_log()}"
                )
            time.sleep(0.05)

    @contextmanager
    def hold(self, method: str, path: str) -> Iterator[Hold]:
        """Hold the fake's answer to the next ``method`` request for ``path`` (over HTTP,
        while ``serving``) until the block ends: whoever sent it waits meanwhile. The
        service gives up on a GitHub request after ``REQUEST_TIMEOUT``, so holding the
        answer that long fails the block rather than let the service go on without it."""
        hold = Hold()
        answer = self.github.handle

        def handle(request: httpx.Request) -> httpx.Response:
            if request.method == method and request.url.path == path and hold.since is None:
                hold.since = time.monotonic()
                hold.reached.set()
                hold.released.wait()
            return answer(request)

        self.github.handle = handle  # type: ignore[method-assign]
        try:
            yield hold
        finally:
            held = 0.0 if hold.since is None else time.monotonic() - hold.since
            hold.released.set()
            self.github.handle = answer  # type: ignore[method-assign]
            if held >= REQUEST_TIMEOUT:  # a failure of the block stays its context
                raise AssertionError(
                    f"{method} {path} held {held:.0f}s, past the service's GitHub timeout"
                )

    def _serve_log(self) -> str:
        log = self.directory / "serve.log"
        return log.read_text(errors="replace") if log.exists() else "(none)"


@dataclass
class Hold:
    """A fake GitHub answer held back (``Scenario.hold``)."""

    reached: threading.Event = field(default_factory=threading.Event)
    """Set when the request arrives."""
    released: threading.Event = field(default_factory=threading.Event)
    since: float | None = None
    """``time.monotonic()`` when the request arrived."""

    def wait_reached(self) -> None:
        if not self.reached.wait(PATIENCE):
            raise AssertionError("the held request never arrived")


def _profile(repo: str, stage: str) -> str:
    return yaml.safe_dump(
        {
            "repo": repo,
            "exec_image": "python:3.12-slim",
            "reproduction_platforms": ["linux"],
            "write_stage": stage,
            "label_map": _LABEL_MAP,
        }
    )


def _thread(body: str) -> dict[str, Any]:
    """The GraphQL object of an item never edited."""
    return {
        "body": body,
        "lastEditedAt": None,
        "userContentEdits": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    }


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(PATIENCE)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
