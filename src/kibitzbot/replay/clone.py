"""The restricted clone a Replay job runs on, and where its history comes from.

Replay must not let the agent see the fix. Every worktree of a Replay job (the phases' and
the Reproduction re-run's) is cloned from a restricted clone holding exactly one commit and
its ancestors: a bare repository with a single branch at that commit, no remote, no tags,
no reflog and no object that commit does not reach. It is built by fetching that one
commit from a full source clone, so the pack carries nothing newer, and checked before use.

The full source is the repository's bare clone in the clone pool, brought up to date with
its default branch first (``ClonePool.sync``, the same fetch live runs use). A
``SourceClones`` callable hands it over together with the default branch's commit: Replay
only runs fixes merged into that history.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kibitzbot.clone_pool import CloneError, ClonePool
from kibitzbot.runtime.worktree import WorktreeError, run_git

if TYPE_CHECKING:
    from kibitzbot.github import GitHubApp

SourceClones = Callable[[str], tuple[Path, str]]
"""``repo -> (clone, default-branch commit)``: a clone holding the default branch's full
history, just synced."""

BRANCH = "refs/heads/replay"
"""The restricted clone's only ref."""


class ReplayCloneError(RuntimeError):
    pass


def clone_pool_sources(clones: ClonePool, github: GitHubApp) -> SourceClones:
    """The clone pool's clone of a repository, after fetching its default branch."""

    def source(repo: str) -> tuple[Path, str]:
        try:
            return clones.sync(repo, github.default_branch(repo))
        except CloneError as exc:
            raise ReplayCloneError(f"clone pool: {exc}") from None

    return source


def on_branch(source: Path, commit: str, tip: str) -> bool:
    """Whether ``commit`` is in the history of ``tip``."""
    try:
        _git(source, "merge-base", "--is-ancestor", commit, tip)
    except WorktreeError:
        return False
    return True


def resolve(source: Path, revision: str) -> str:
    """Full id of the commit ``revision`` names in ``source``."""
    try:
        return _git(source, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    except WorktreeError:
        raise ReplayCloneError(f"{revision} is not a commit in the source clone") from None


def first_parent(source: Path, commit: str) -> str:
    """The first parent of ``commit``: the base branch just before a merge."""
    resolve(source, commit)
    try:
        return _git(source, "rev-parse", "--verify", "--quiet", f"{commit}^1^{{commit}}")
    except WorktreeError:
        raise ReplayCloneError(f"{commit} has no parent") from None


def same_content(source: Path, a: str, b: str) -> bool:
    """Whether commits ``a`` and ``b`` (both in ``source``) hold the same tree."""
    return _git(source, "rev-parse", f"{a}^{{tree}}") == _git(source, "rev-parse", f"{b}^{{tree}}")


def pull_request_commits(source: Path, merge: str) -> tuple[tuple[str, int], ...]:
    """The commits only the pull request merged at ``merge`` brings (``rev-list
    <merge>^1..<merge>``, ``merge`` included), each with the length of the shortest prefix
    (at least 7) that names it unambiguously in ``source``."""
    listed = _git(
        source,
        "rev-list",
        "--no-commit-header",
        "--abbrev=7",
        "--format=%H %h",
        f"{merge}^1..{merge}",
    )
    return tuple(
        (commit, len(short)) for commit, short in (line.split() for line in listed.splitlines())
    )


def build_restricted_clone(source: Path, commit: str, dest: Path) -> dict[str, Any]:
    """Create ``dest`` as the restricted clone of ``source`` at ``commit`` and return what
    ``check_restricted_clone`` found. ``dest`` must not exist."""
    commit = resolve(source, commit)
    object_format = _git(source, "rev-parse", "--show-object-format")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{dest.name}-", dir=dest.parent) as tmp:
        staged = Path(tmp) / "clone"
        try:
            _git(
                None,
                "init",
                "--quiet",
                "--bare",
                "--template=",
                f"--object-format={object_format}",
                str(staged),
            )
            _git(staged, "config", "core.logAllRefUpdates", "false")
            _git(
                staged,
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-write-fetch-head",
                "--no-recurse-submodules",
                "--",
                str(source.resolve()),
                commit,
            )
            _git(staged, "update-ref", "--no-deref", BRANCH, commit)
            _git(staged, "symbolic-ref", "HEAD", BRANCH)
        except WorktreeError as exc:
            raise ReplayCloneError(f"restricted clone at {commit}: {exc}") from None
        staged.rename(dest)
    return check_restricted_clone(dest, commit)


def check_restricted_clone(clone: Path, commit: str) -> dict[str, Any]:
    """Verify that ``clone`` holds ``commit``, its ancestors and nothing else: its only ref
    is ``BRANCH`` at ``commit``, it has no remote and no reflog, and every object in it,
    loose or packed, is reachable from ``commit``. Returns the facts it checked."""
    refs = _git(clone, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
    remotes = _git(clone, "remote").split()
    head = _git(clone, "symbolic-ref", "HEAD")
    reachable = set(_git(clone, "rev-list", "--objects", "--no-object-names", commit).split())
    stored = set(
        _git(
            clone, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)", "--unordered"
        ).split()
    )
    commits = len(_git(clone, "rev-list", commit).split())
    logs = clone / "logs"
    reflogs = [p for p in logs.rglob("*") if p.is_file()] if logs.exists() else []
    problems = []
    if refs != [f"{BRANCH} {commit}"]:
        problems.append(f"refs other than {BRANCH} at {commit}: {refs}")
    if head != BRANCH:
        problems.append(f"HEAD is {head}")
    if remotes:
        problems.append(f"remotes configured: {remotes}")
    if reflogs:
        problems.append("reflog present")
    if (clone / "objects" / "info" / "alternates").exists():
        problems.append("borrows objects from another repository")
    if stored - reachable:
        problems.append(f"{len(stored - reachable)} objects not reachable from {commit}")
    if problems:
        raise ReplayCloneError("restricted clone check failed: " + "; ".join(problems))
    return {
        "commit": commit,
        "commits": commits,
        "objects": len(stored),
        "refs": [BRANCH],
        "remotes": [],
    }


def remove_clone(clone: Path) -> None:
    if clone.exists():
        shutil.rmtree(clone)


def _git(cwd: Path | None, *args: str) -> str:
    return run_git(cwd, args).decode("utf-8", "replace").strip()
