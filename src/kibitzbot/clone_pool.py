"""The clone pool: one bare clone per repository, the source of every live run's worktree.

Before each live triage run the repository's default branch is fetched into its clone
(created on first use) and the run is pinned to the commit that fetch brought, so the
commit always exists in the source the Phase runner clones from.

The remote is ``remote.format(repo=<owner/name>)``: GitHub over HTTPS in production, a
local path or ``file://`` URL in tests. An installation token, when the App has one for
the repository, reaches git only through the environment of that one git process, as an
``http.extraHeader`` set with ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_0``/
``GIT_CONFIG_VALUE_0``: never in the clone's configuration, the remote URL, a command
line or a log line. The pool itself is never mounted into a container; runs get a
separate clone without a remote (``kibitzbot.runtime.worktree``).
"""

from __future__ import annotations

import base64
import tempfile
from collections.abc import Callable
from pathlib import Path

from kibitzbot.runtime.worktree import WorktreeError, run_git

GITHUB_REMOTE = "https://github.com/{repo}.git"


class CloneError(RuntimeError):
    pass


def auth_env(token: str | None) -> dict[str, str]:
    """Environment giving one git process the token as an HTTP header (empty without one)."""
    if token is None:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


class ClonePool:
    def __init__(
        self,
        root: Path,
        remote: str = GITHUB_REMOTE,
        token: Callable[[str], str | None] = lambda repo: None,
    ) -> None:
        self.root = root
        self._remote = remote
        self._token = token

    def path(self, repo: str) -> Path:
        return self.root.joinpath(*repo.split("/"))

    def remote(self, repo: str) -> str:
        return self._remote.format(repo=repo)

    def sync(self, repo: str, branch: str) -> tuple[Path, str]:
        """Fetch ``branch`` into the repository's clone; returns the clone and the commit
        the branch points at after the fetch."""
        dest = self.path(repo)
        url = self.remote(repo)
        env = auth_env(self._token(repo))
        try:
            if not (dest / "HEAD").exists():
                self._create(dest, url, env)
            run_git(
                dest,
                (
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--",
                    url,
                    f"+refs/heads/{branch}:refs/heads/{branch}",
                ),
                env=env,
            )
            commit = run_git(dest, ("rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"))
        except WorktreeError as exc:
            raise CloneError(f"{repo}: {exc}") from None
        return dest, commit.decode().strip()

    @staticmethod
    def _create(dest: Path, url: str, env: dict[str, str]) -> None:
        """A new bare clone, moved into place only once it is complete. Another process
        (the service or a CLI command) may install the same clone first; that one is used."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f".{dest.name}-", dir=dest.parent) as tmp:
            staged = Path(tmp) / "clone"
            run_git(
                None, ("clone", "--bare", "--quiet", "--no-tags", "--", url, str(staged)), env=env
            )
            try:
                staged.rename(dest)
            except OSError:
                if not (dest / "HEAD").exists():
                    raise
