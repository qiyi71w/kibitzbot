"""The run's checkout, created from ``RunContext.source`` only.

A self-contained clone (own object store, no remote, detached at the run's commit), so
it works when mounted alone into a container and carries no path back to the source.
Git runs without the operator's global or system configuration, so no filter or hook
configured on the host applies to repository content.

The agent's changes to a checkout (scratch tests, small programs) can be taken out as a
patch and applied to a clean checkout of the same commit, for the Replay re-run.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Mapping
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


def workspace_patch(worktree: Path) -> bytes:
    """Changes to the checkout against its HEAD as a binary patch, new files included and
    ignored files left out.

    Only reads the checkout: the index and new objects go to a temporary directory, so this
    works on a checkout the container user owns.
    """
    with tempfile.TemporaryDirectory(prefix="kibitz-patch-") as tmp:
        objects = Path(tmp) / "objects"
        objects.mkdir()
        env = {
            "GIT_INDEX_FILE": str(Path(tmp) / "index"),
            "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(worktree.resolve() / ".git" / "objects"),
        }
        _run_git(worktree, ("read-tree", "HEAD"), env=env)
        _run_git(worktree, ("add", "--all"), env=env)
        return _run_git(
            worktree,
            ("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "HEAD"),
            env=env,
        )


def apply_patch(worktree: Path, patch: bytes) -> None:
    """Apply a ``workspace_patch`` to a checkout of the same commit."""
    if patch.strip():
        _run_git(worktree, ("apply", "--binary", "--whitespace=nowarn", "-"), stdin=patch)


def _git(cwd: Path | None, *args: str) -> str:
    return _run_git(cwd, args).decode("utf-8", "replace").strip()


def _run_git(
    cwd: Path | None,
    args: tuple[str, ...],
    *,
    env: Mapping[str, str] | None = None,
    stdin: bytes | None = None,
) -> bytes:
    base_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "LANG": "C.UTF-8",
    }
    base = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "advice.detachedHead=false",
        # After a run the container user owns the checkout.
        "-c",
        "safe.directory=*",
    ]
    if cwd is not None:
        base += ["-C", str(cwd)]
    proc = subprocess.run(  # noqa: S603
        [*base, *args],
        input=stdin,
        capture_output=True,
        env={**base_env, **(env or {})},
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace").strip()[-500:]
        raise WorktreeError(f"git {args[0]} failed: {stderr}")
    return proc.stdout
