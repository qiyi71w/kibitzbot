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
import stat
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


PATCH_MAX_BYTES = 32 * 1024**2
"""Most bytes of new and changed files a Replay re-run takes over. The agent's own files
(scratch tests, small programs) take kilobytes and build output is ignored; the patch is
held in memory and stored with the run record, so this keeps both far below the service's
memory limit."""
PATCH_MAX_FILES = 10_000
"""Most new and changed files a Replay re-run takes over."""


class PatchTooLarge(WorktreeError):
    pass


def workspace_patch(
    worktree: Path,
    source: Path,
    commit: str,
    *,
    scratch: Path,
    max_bytes: int = PATCH_MAX_BYTES,
    max_files: int = PATCH_MAX_FILES,
) -> bytes:
    """Changes to the checkout against ``commit`` as a binary patch, new files included and
    ignored files left out, as are the workspace customization directories (emptied before
    the run and read-only in it, see ``environment.pin_customization_dirs``).

    The checkout's files are only read, as the work tree of a private repository created
    in ``scratch`` (its own configuration, index and new objects) that borrows the objects
    of the run's ``source``. Whatever the containers wrote into the checkout's ``.git``
    (filter drivers, an fsmonitor hook, other configuration, refs, objects) is never
    consulted, and without a configured driver an attribute in the checkout runs nothing.

    Before git stores or reads any content, the new and changed files are counted and
    measured (``lstat``); beyond ``max_files`` or ``max_bytes`` this fails with
    ``PatchTooLarge``.
    """
    objects = _git(source, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix="kibitz-patch-", dir=scratch) as tmp:
        git_dir = Path(tmp) / "git"
        _git(None, "init", "--quiet", "--bare", "--template=", str(git_dir))
        work = worktree.resolve()
        env = {
            "GIT_DIR": str(git_dir),
            "GIT_WORK_TREE": str(work),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
            "TMPDIR": tmp,
        }
        run_git(work, ("read-tree", commit), env=env)
        pinned = [f":(top,exclude){name}" for name in WORKSPACE_CUSTOMIZATION_DIRS]
        files, size = _change_size(work, commit, pinned, env)
        if files > max_files or size > max_bytes:
            raise PatchTooLarge(
                f"{files} new or changed files with {size} bytes; at most {max_files} files "
                f"and {max_bytes} bytes are taken over"
            )
        run_git(work, ("add", "--all", "--", ".", *pinned), env=env)
        return run_git(
            work,
            ("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", commit),
            env=env,
        )


def _change_size(
    work: Path, commit: str, pinned: list[str], env: Mapping[str, str]
) -> tuple[int, int]:
    """How many files ``git add`` would store for the checkout, and their total size: every
    untracked file that is not ignored, and every tracked file whose type or size differs
    from the commit's (one of the same size adds at most what the commit already holds)."""
    committed: dict[bytes, tuple[bytes, int]] = {}
    listing = run_git(work, ("ls-tree", "-r", "-l", "-z", commit), env=env)
    for entry in filter(None, listing.split(b"\0")):
        meta, path = entry.split(b"\t", 1)
        mode, _, _, size = meta.split()
        committed[path] = (mode, int(size) if size != b"-" else 0)
    untracked = run_git(
        work, ("ls-files", "-z", "--others", "--exclude-standard", "--", ".", *pinned), env=env
    )
    root = os.fsencode(work)
    files = size = 0
    for path in [*filter(None, untracked.split(b"\0")), *committed]:
        try:
            info = os.lstat(os.path.join(root, path))
        except FileNotFoundError:
            continue
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            continue
        if path in committed:
            mode, length = committed[path]
            link = stat.S_ISLNK(info.st_mode)
            if (mode == b"120000") == link and info.st_size == length:
                continue
        files += 1
        size += info.st_size
    return files, size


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
