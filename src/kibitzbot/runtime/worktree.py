"""The run's checkout, created from ``RunContext.source`` only.

A self-contained clone (own object store, no remote, detached at the run's commit), so
it works when mounted alone into a container and carries no path back to the source.
Git runs without the operator's global or system configuration, so no filter or hook
configured on the host applies to repository content.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


class WorktreeError(RuntimeError):
    pass


def create_worktree(source: Path, commit: str, dest: Path) -> str:
    """Clone ``source`` into ``dest`` and check out ``commit``; returns the full commit id."""
    if not (source / ".git").exists() and not (source / "HEAD").exists():
        raise WorktreeError(f"run source is not a git repository: {source}")
    _git(None, "clone", "--quiet", "--no-hardlinks", "--no-checkout", "--", str(source), str(dest))
    _git(dest, "remote", "remove", "origin")
    try:
        resolved = _git(dest, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}")
    except WorktreeError:
        raise WorktreeError(f"commit {commit} is not in the run source") from None
    _git(dest, "checkout", "--quiet", "--detach", resolved)
    return resolved


def _git(cwd: Path | None, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LANG": "C.UTF-8",
    }
    base = ["git", "-c", "core.hooksPath=/dev/null", "-c", "advice.detachedHead=false"]
    if cwd is not None:
        base += ["-C", str(cwd)]
    proc = subprocess.run(  # noqa: S603
        [*base, *args], capture_output=True, text=True, env=env, check=False
    )
    if proc.returncode != 0:
        raise WorktreeError(f"git {args[0]} failed: {proc.stderr.strip()[-500:]}")
    return proc.stdout.strip()
