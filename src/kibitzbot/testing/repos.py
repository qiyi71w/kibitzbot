"""Local Git repositories standing in for GitHub remotes of the clone pool."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

_GIT = shutil.which("git") or "git"

_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": "/nonexistent",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "kibitzbot tests",
    "GIT_AUTHOR_EMAIL": "tests@example.invalid",
    "GIT_AUTHOR_DATE": "2026-11-01T00:00:00Z",
    "GIT_COMMITTER_NAME": "kibitzbot tests",
    "GIT_COMMITTER_EMAIL": "tests@example.invalid",
    "GIT_COMMITTER_DATE": "2026-11-01T00:00:00Z",
    "LANG": "C.UTF-8",
}


def _git(*args: str) -> str:
    command = [_GIT, *args]
    proc = subprocess.run(command, env=_ENV, check=True, capture_output=True, text=True)  # noqa: S603
    return proc.stdout.strip()


def make_bare_repo(path: Path, files: Mapping[str, str], message: str = "first") -> str:
    """A bare repository at ``path`` whose ``main`` holds ``files`` in one commit; returns
    the commit id."""
    with tempfile.TemporaryDirectory(prefix="kibitz-repo-") as tmp:
        work = Path(tmp)
        _git("-C", tmp, "init", "--quiet", "--initial-branch=main")
        for name, text in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text)
        _git("-C", tmp, "add", "--all")
        _git("-C", tmp, "commit", "--quiet", "-m", message)
        path.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--bare", "--quiet", tmp, str(path))
    return _git("-C", str(path), "rev-parse", "refs/heads/main")


def commit_files(path: Path, files: Mapping[str, str], message: str) -> str:
    """A new commit on ``main`` of the bare repository at ``path``; returns its id."""
    with tempfile.TemporaryDirectory(prefix="kibitz-repo-") as tmp:
        _git("clone", "--quiet", str(path), tmp)
        for name, text in files.items():
            (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(tmp) / name).write_text(text)
        _git("-C", tmp, "add", "--all")
        _git("-C", tmp, "commit", "--quiet", "-m", message)
        _git("-C", tmp, "push", "--quiet", "origin", "main")
    return _git("-C", str(path), "rev-parse", "refs/heads/main")
