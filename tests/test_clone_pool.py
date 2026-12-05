"""Clone pool: the live run source is fetched before each run; tokens never stay behind."""

from __future__ import annotations

import base64
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import APP_ID, TARGET, Env
from kibitzbot import clone_pool
from kibitzbot.clone_pool import CloneError, ClonePool
from kibitzbot.github import GitHubApp
from kibitzbot.phases import Phase
from kibitzbot.testing.fake_runner import classification_verdict, succeeded
from kibitzbot.testing.repos import commit_files, make_bare_repo

TOKEN = "ghs_" + "clonepooltoken0123456789"


def _files_containing(root: Path, needle: str) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and needle.encode() in p.read_bytes()]


def test_sync_clones_then_fetches_the_branch_and_keeps_no_token(tmp_path: Path) -> None:
    remotes = tmp_path / "remotes"
    first = make_bare_repo(remotes / TARGET, {"app.py": "print(1)\n"})
    pool = ClonePool(tmp_path / "pool", f"{remotes}/{{repo}}", lambda repo: TOKEN)

    source, commit = pool.sync(TARGET, "main")

    assert (source, commit) == (tmp_path / "pool" / TARGET, first)
    second = commit_files(remotes / TARGET, {"app.py": "print(2)\n"}, "second")
    assert pool.sync(TARGET, "main") == (source, second)
    assert _files_containing(source, TOKEN) == []
    assert (
        _files_containing(source, base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode())
        == []
    )
    config = (source / "config").read_text()
    assert "extraheader" not in config.lower()
    assert f"url = {remotes / TARGET}\n" in config


def test_missing_branch_fails_the_sync(tmp_path: Path) -> None:
    make_bare_repo(tmp_path / "remotes" / TARGET, {"a": "a\n"})
    pool = ClonePool(tmp_path / "pool", f"{tmp_path / 'remotes'}/{{repo}}")

    with pytest.raises(CloneError, match=TARGET):
        pool.sync(TARGET, "develop")


def test_a_clone_another_process_installed_first_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = make_bare_repo(tmp_path / "remotes" / TARGET, {"a": "a\n"})
    remote = f"{tmp_path / 'remotes'}/{{repo}}"
    pool, other = ClonePool(tmp_path / "pool", remote), ClonePool(tmp_path / "pool", remote)
    real_run_git = clone_pool.run_git
    raced = False

    def clone_while_the_other_installs(
        cwd: Path | None, args: tuple[str, ...], **kwargs: Any
    ) -> bytes:
        nonlocal raced
        out = real_run_git(cwd, args, **kwargs)
        if args[0] == "clone" and not raced:
            raced = True
            other.sync(TARGET, "main")
        return out

    monkeypatch.setattr(clone_pool, "run_git", clone_while_the_other_installs)

    assert pool.sync(TARGET, "main") == (tmp_path / "pool" / TARGET, first)
    assert raced
    assert [p.name for p in (tmp_path / "pool" / TARGET).parent.iterdir()] == ["widgets"]


def _recorder(seen: list[str]) -> type[BaseHTTPRequestHandler]:
    class Recorder(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization", ""))
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Recorder


@pytest.fixture
def http_remote() -> Iterator[tuple[str, list[str]]]:
    seen: list[str] = []
    handler = _recorder(seen)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/{{repo}}.git", seen
    finally:
        server.shutdown()
        server.server_close()


def test_token_reaches_the_remote_only_as_a_request_header(
    tmp_path: Path, http_remote: tuple[str, list[str]]
) -> None:
    remote, seen = http_remote
    pool = ClonePool(tmp_path / "pool", remote, lambda repo: TOKEN)

    with pytest.raises(CloneError) as caught:
        pool.sync(TARGET, "main")

    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert seen
    assert set(seen) == {f"Basic {basic}"}
    assert TOKEN not in str(caught.value)
    assert basic not in str(caught.value)
    # A failed first clone leaves nothing behind in the pool.
    assert list((tmp_path / "pool").rglob("*")) == [tmp_path / "pool" / "example"]


def test_public_repository_is_fetched_without_credentials(
    tmp_path: Path, http_remote: tuple[str, list[str]]
) -> None:
    remote, seen = http_remote
    pool = ClonePool(tmp_path / "pool", remote, lambda repo: None)

    with pytest.raises(CloneError):
        pool.sync(TARGET, "main")

    assert seen
    assert set(seen) == {""}


def test_run_uses_the_commit_the_fetch_brought(env: Env, tmp_path: Path) -> None:
    remotes = tmp_path / "own-remotes"
    make_bare_repo(remotes / TARGET, {"app.py": "print(1)\n"})
    head = commit_files(remotes / TARGET, {"app.py": "print(2)\n"}, "second")
    env.remotes = remotes
    env.start([(Phase.CLASSIFICATION, succeeded(classification_verdict(needs_reproduction=False)))])

    env.open_issue(1)
    env.step()

    assert env.state(TARGET, 1) == "reported"
    [call] = env.runner.calls
    assert (call.ctx.commit, call.ctx.source) == (head, env.tmp / "clones" / TARGET)


def test_failed_fetch_fails_the_job_before_any_phase(env: Env, tmp_path: Path) -> None:
    env.remotes = tmp_path / "no-remotes"
    env.start()

    env.open_issue(1)
    env.step()

    assert env.state(TARGET, 1) == "failed"
    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert (record.last_error or "").startswith("clone pool: ")
    assert env.runner.calls == []
    assert env.drafts() == {}


def test_git_gets_a_token_only_for_installed_repositories(env: Env) -> None:
    env.github.add_repo("example/public-lib", None, public=True)
    app = GitHubApp(
        APP_ID,
        env.private_key,
        transport=env.github.transport(),
        public_read_installation=1,
    )

    token = app.installation_token(TARGET)

    assert token is not None
    assert token.startswith("ghs_")
    # Read through the public-read installation: git fetches public data without credentials.
    assert app.installation_token("example/public-lib") is None
