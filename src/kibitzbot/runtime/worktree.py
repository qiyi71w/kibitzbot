"""The run's checkout, created from ``RunContext.source`` only.

A self-contained clone (own object store, no remote, detached at the run's commit), so
it works when mounted alone into a container and carries no path back to the source.
Git runs without the operator's global or system configuration, so no filter or hook
configured on the host applies to repository content.

The agent's changes to a checkout (scratch tests, small programs) can be taken out as a
patch and applied to a clean checkout of the same commit, for the Replay re-run. Once the
containers had the checkout, all of it is data, its ``.git`` included: the host never runs
git with that ``.git`` as the repository (see ``workspace_patch``).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from kibitzbot.runtime.settings import WORKSPACE_CUSTOMIZATION_DIRS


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


def workspace_patch(worktree: Path, source: Path, commit: str) -> bytes:
    """Changes to the checkout against ``commit`` as a binary patch, new files included and
    ignored files left out, as are the workspace customization directories (emptied before
    the run and read-only in it, see ``environment.pin_customization_dirs``).

    The checkout's files are only read, as the work tree of a private repository created
    here (its own configuration, index and new objects) that borrows the objects of the
    run's ``source``. Whatever the containers wrote into the checkout's ``.git`` (filter
    drivers, an fsmonitor hook, other configuration, refs, objects) is never consulted, and
    without a configured driver an attribute in the checkout runs nothing.
    """
    objects = _git(source, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix="kibitz-patch-") as tmp:
        git_dir = Path(tmp) / "git"
        _git(None, "init", "--quiet", "--bare", "--template=", str(git_dir))
        work = worktree.resolve()
        env = {
            "GIT_DIR": str(git_dir),
            "GIT_WORK_TREE": str(work),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
        }
        run_git(work, ("read-tree", commit), env=env)
        pinned = [f":(top,exclude){name}" for name in WORKSPACE_CUSTOMIZATION_DIRS]
        run_git(work, ("add", "--all", "--", ".", *pinned), env=env)
        return run_git(
            work,
            ("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", commit),
            env=env,
        )


def apply_patch(worktree: Path, patch: bytes) -> None:
    """Apply a ``workspace_patch`` to a fresh checkout of the same commit. ``git apply``
    refuses paths into ``.git``, outside the work tree or beyond a symbolic link, so the
    untrusted patch only changes the checkout's files."""
    if patch.strip():
        run_git(worktree, ("apply", "--binary", "--whitespace=nowarn", "-"), stdin=patch)


def _git(cwd: Path | None, *args: str) -> str:
    return run_git(cwd, args).decode("utf-8", "replace").strip()


def run_git(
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
        "core.fsmonitor=false",
        "-c",
        "advice.detachedHead=false",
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
