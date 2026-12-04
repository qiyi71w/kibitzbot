"""Local end-to-end scenario: ``serve`` with the real Phase runner against a fake GitHub.

Everything GitHub-side is synthetic and local: a small program with a known bug in a local
bare repository (the clone pool's remote), an issue describing the bug on a fake GitHub
served over HTTP, a throwaway App key pair, and a Linux profile at the ``shadow`` stage
whose Exec image is a stock Python image. Only the agy model calls leave the machine.

Usage (one terminal each for ``github`` and ``serve``)::

    python -m kibitzbot.testing.local_e2e prepare DIR
    python -m kibitzbot.testing.local_e2e login DIR --token TOKEN_FILE --scope SCOPE_FILE
    python -m kibitzbot.testing.local_e2e github DIR
    kibitz --config DIR/kibitz.toml serve
    kibitz --config DIR/kibitz.toml retry kibitz-e2e/calc#1

``github`` appends every request it answers to ``DIR/github-requests.jsonl`` (method, path,
kind of credential, status, and the body of every write); Drafts are the ``POST`` requests
to the shadow repository.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from kibitzbot.testing.fake_github import FakeGitHub, generate_app_key, serve_http
from kibitzbot.testing.repos import make_bare_repo

REPO = "kibitz-e2e/calc"
SHADOW = "kibitz-e2e/kibitzbot-shadow"
OPERATOR = "e2e-operator"
REPORTER = "e2e-reporter"
APP_ID = "8008"
ISSUE_NUMBER = 1
REQUEST_LOG = "github-requests.jsonl"

PROGRAM = {
    "calc.py": (
        '"""Small statistics helpers."""\n'
        "\n"
        "import sys\n"
        "\n"
        "\n"
        "def mean(values):\n"
        "    return sum(values) / (len(values) - 1)\n"
        "\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    print(mean([float(v) for v in sys.argv[1:]]))\n"
    ),
    "README.md": "# calc\n\nPrints the mean of its arguments: `python3 calc.py 2 4`.\n",
}
"""The synthetic program: ``mean`` divides by one less than the number of values."""

ISSUE_TITLE = "mean of 2 and 4 is printed as 6.0"
ISSUE_BODY = (
    "`python3 calc.py 2 4` prints `6.0`, but the mean of 2 and 4 is `3.0`.\n"
    "`calc.mean([2, 4])` returns 6.0 as well. Python 3.12 on Linux."
)

PROFILE = f"""\
repo: {REPO}
exec_image: python:3.12-slim
reproduction_platforms: [linux]
label_map:
  bug: bug
  documentation: documentation
  enhancement: enhancement
  proposal: enhancement
  question: question
  wontfix: wontfix
  invalid: invalid
  duplicate: duplicate
  needs-info: null
write_stage: shadow
build_hints: "One Python 3 file without dependencies; run it with `python3 calc.py <numbers>`."
"""


def prepare(
    directory: Path, *, github_port: int, webhook_port: int, prefix: str = "kibitze2e"
) -> Path:
    """Write the scenario into the new or empty ``directory``; returns the config path."""
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise SystemExit(f"{directory} is not empty")
    private, public = generate_app_key()
    (directory / "app.pem").write_text(private)
    (directory / "app.pem").chmod(0o600)
    (directory / "app.pub").write_text(public)
    (directory / "webhook-secret").write_text("local-e2e-webhook-secret\n")
    (directory / "webhook-secret").chmod(0o600)
    make_bare_repo(directory / "remotes" / REPO, PROGRAM, "calc: mean of the arguments")
    profile = directory / "profiles" / f"{REPO.replace('/', '-')}.yaml"
    profile.parent.mkdir()
    profile.write_text(PROFILE)
    config = directory / "kibitz.toml"
    config.write_text(
        f"""\
database = "state/kibitz.db"
profiles_dir = "profiles"
clone_pool = "state/clones"
clone_remote = "remotes/{{repo}}"
port = {webhook_port}
poll_seconds = 5

[github]
app_id = "{APP_ID}"
private_key_file = "app.pem"
webhook_secret_file = "webhook-secret"
api_url = "http://127.0.0.1:{github_port}"

[shadow]
repo = "{SHADOW}"
operator = "{OPERATOR}"

[runner]
kind = "container"
state_dir = "state/runtime"
prefix = "{prefix}"
"""
    )
    (directory / "github-port").write_text(f"{github_port}\n")
    # A fresh state directory makes image pruning due at once, and pruning removes every
    # kibitzbot image this scenario does not use. Mark it done, so the scenario leaves the
    # daemon's other kibitzbot images alone.
    stamp = directory / "state" / "runtime" / "image-prune.json"
    stamp.parent.mkdir(parents=True)
    stamp.write_text(json.dumps({"last": datetime.now(UTC).isoformat(), "removed": []}))
    return config


class RecordingGitHub(FakeGitHub):
    """The fake GitHub, appending every answered request to a JSON Lines file."""

    def __init__(self, app_id: str, public_key: str, log: Path) -> None:
        super().__init__(app_id, public_key)
        self._log = log
        self._log_lock = threading.Lock()

    def handle(self, request: httpx.Request) -> httpx.Response:
        response = super().handle(request)
        auth = request.headers.get("Authorization", "")
        entry: dict[str, Any] = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "method": request.method,
            "path": request.url.path,
            "auth": "app-jwt"
            if auth.startswith("Bearer ")
            else "installation-token"
            if auth
            else "none",
            "status": response.status_code,
        }
        if request.method != "GET" and request.content:
            entry["body"] = json.loads(request.content)
        with self._log_lock, self._log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return response


def fake_github(directory: Path) -> RecordingGitHub:
    """The scenario's GitHub: the program's repository with the bug report, and the
    shadow repository, both with the App installed."""
    fake = RecordingGitHub(APP_ID, (directory / "app.pub").read_text(), directory / REQUEST_LOG)
    fake.add_repo(REPO, 1)
    fake.add_repo(SHADOW, 2)
    fake.add_issue(REPO, ISSUE_NUMBER, title=ISSUE_TITLE, body=ISSUE_BODY, author=REPORTER)
    return fake


@contextmanager
def serving(directory: Path) -> Iterator[RecordingGitHub]:
    """The scenario's fake GitHub on the port the config names."""
    fake = fake_github(directory)
    port = int((directory / "github-port").read_text())
    with serve_http(fake, port):
        yield fake


def install_login(config: Path, token: Path, scope: Path) -> None:
    """Copy an agy login into the run environment's credential store (originals untouched)."""
    from kibitzbot.config import load_config
    from kibitzbot.runtime.environment import DockerBackend
    from kibitzbot.service import runtime_config

    DockerBackend(runtime_config(load_config(config))).credentials.install(token, scope)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m kibitzbot.testing.local_e2e")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare", help="write the scenario into an empty directory")
    p.add_argument("dir", type=Path)
    p.add_argument("--github-port", type=int, default=18080)
    p.add_argument("--webhook-port", type=int, default=18787)
    p.add_argument("--prefix", default="kibitze2e", help="name prefix of Docker resources")
    login = commands.add_parser("login", help="copy an agy login into the credential store")
    login.add_argument("dir", type=Path)
    login.add_argument("--token", type=Path, required=True)
    login.add_argument("--scope", type=Path, required=True)
    github = commands.add_parser("github", help="serve the fake GitHub until interrupted")
    github.add_argument("dir", type=Path)
    args = parser.parse_args(argv)
    directory = args.dir.resolve()
    if args.command == "prepare":
        config = prepare(
            directory,
            github_port=args.github_port,
            webhook_port=args.webhook_port,
            prefix=args.prefix,
        )
        print(f"config: {config}")
    elif args.command == "login":
        install_login(directory / "kibitz.toml", args.token, args.scope)
        print("agy login copied into the credential store")
    else:
        with serving(directory), contextlib.suppress(KeyboardInterrupt):
            print(f"fake GitHub on 127.0.0.1:{(directory / 'github-port').read_text().strip()}")
            print(f"requests: {directory / REQUEST_LOG}", flush=True)
            threading.Event().wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
