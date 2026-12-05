"""The run's checkout as data: taking the agent's changes out of it and applying them.

After a run the checkout, its ``.git`` included, holds whatever the containers wrote. Taking
the patch must not run anything that checkout configures, and applying an untrusted patch
must stay inside the new checkout's work tree.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from kibitzbot.runtime.environment import pin_customization_dirs
from kibitzbot.runtime.settings import WORKSPACE_CUSTOMIZATION_DIRS
from kibitzbot.runtime.worktree import (
    PatchTooLarge,
    WorktreeError,
    apply_patch,
    create_worktree,
    workspace_patch,
)
from kibitzbot.testing.repos import git, make_repo

BINARY = bytes(range(256)) * 4


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "source"
    make_repo(
        repo,
        {
            "calc.py": "def mean(v):\n    return sum(v) / (len(v) - 1)\n",
            "README.md": "# calc\n",
            "old.txt": "to be deleted\n",
            ".gitignore": "build/\n",
        },
    )
    (repo / "data.bin").write_bytes(BINARY)
    git("-C", str(repo), "add", "data.bin")
    git("-C", str(repo), "commit", "-q", "-m", "binary")
    return repo, git("-C", str(repo), "rev-parse", "HEAD")


def _checkout(source: tuple[Path, str], dest: Path) -> Path:
    repo, commit = source
    create_worktree(repo, commit, dest)
    return dest


def _scratch(work: Path) -> Path:
    scratch = work.parent / f"{work.name}-scratch"
    scratch.mkdir(exist_ok=True)
    return scratch


def _patch(work: Path, source: tuple[Path, str], **limits: int) -> bytes:
    repo, commit = source
    return workspace_patch(work, repo, commit, scratch=_scratch(work), **limits)


def test_the_patch_is_made_in_the_run_scratch_directory_not_the_system_tmp(
    tmp_path: Path, source: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    work = _checkout(source, tmp_path / "work")
    (work / "new.txt").write_text("new\n")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "no-system-tmp"))

    patch = _patch(work, source)

    assert b"+++ b/new.txt" in patch
    assert list(_scratch(work).iterdir()) == []


@pytest.mark.parametrize(
    ("change", "limits"),
    [
        ("big-new-file", {"max_bytes": 4096}),
        ("grown-tracked-file", {"max_bytes": 4096}),
        ("many-new-files", {"max_files": 20}),
    ],
)
def test_changes_beyond_the_limits_fail_before_git_stores_them(
    tmp_path: Path, source: tuple[Path, str], change: str, limits: dict[str, int]
) -> None:
    work = _checkout(source, tmp_path / "work")
    if change == "big-new-file":
        (work / "blob.bin").write_bytes(os.urandom(8192))
    elif change == "grown-tracked-file":
        (work / "data.bin").write_bytes(BINARY * 8)
    else:
        for index in range(21):
            (work / f"f{index}.txt").write_text("x\n")

    with pytest.raises(PatchTooLarge):
        _patch(work, source, **limits)

    assert list(_scratch(work).iterdir()) == []


def test_counting_stops_listing_new_files_once_beyond_the_limit(
    tmp_path: Path, source: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past ``max_files`` the listing of new files is neither read on nor waited for: git
    is stopped while it still has names to write (far more than a pipe holds)."""
    work = _checkout(source, tmp_path / "work")
    for index in range(2000):
        (work / f"{index:04}{'x' * 200}.txt").touch()
    started: list[subprocess.Popen[bytes]] = []

    class Recording(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            started.append(self)

    measured: list[str] = []
    lstat = os.lstat

    def counting(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if os.fsdecode(path).endswith(".txt"):
            measured.append(os.fsdecode(path))
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    monkeypatch.setattr(os, "lstat", counting)

    with pytest.raises(PatchTooLarge):
        _patch(work, source, max_files=5)

    assert len(measured) <= 6
    (listing,) = [proc for proc in started if "ls-files" in proc.args]
    assert listing.returncode == -signal.SIGKILL


def test_ignored_and_same_size_files_do_not_count_toward_the_limits(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    work = _checkout(source, tmp_path / "work")
    (work / "build").mkdir()
    (work / "build" / "out.o").write_bytes(os.urandom(65536))
    (work / "data.bin").write_bytes(BINARY[::-1])
    (work / "test_mean.py").write_text("assert True\n")

    patch = _patch(work, source, max_bytes=4096, max_files=1)

    assert b"test_mean.py" in patch
    assert b"data.bin" in patch
    assert b"out.o" not in patch


def test_the_patch_is_taken_against_the_run_commit_whatever_the_checkout_git_holds(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    work = _checkout(source, tmp_path / "work")
    (work / "calc.py").write_text("def mean(v):\n    return sum(v) / len(v)\n")
    shutil.rmtree(work / ".git")
    (work / ".git").write_text("gitdir: /nonexistent\n")

    patch = _patch(work, source)

    assert b"diff --git a/calc.py b/calc.py" in patch
    assert b".git" not in patch.replace(b".gitignore", b"")


def _hostile_git_config(work: Path, marker: Path) -> None:
    """What a container can leave in the checkout: a clean filter for every path and an
    fsmonitor hook, each a script that creates ``marker-<kind>``."""
    scripts = {}
    for kind, body in (("filter", "cat"), ("fsmonitor", "exit 1")):
        script = work / ".git" / f"{kind}-hook"
        script.write_text(f"#!/bin/sh\ntouch {marker}-{kind}\n{body}\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        scripts[kind] = script
    with (work / ".git" / "config").open("a") as f:
        f.write(f'[filter "x"]\n\tclean = {scripts["filter"]}\n')
        f.write(f"[core]\n\tfsmonitor = {scripts['fsmonitor']}\n")
    (work / ".gitattributes").write_text("* filter=x\n")


def test_taking_the_patch_runs_no_filter_the_checkout_configures(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    work = _checkout(source, tmp_path / "work")
    marker = tmp_path / "host-ran"
    _hostile_git_config(work, marker)
    (work / "calc.py").write_text("def mean(v):\n    return sum(v) / len(v)\n")

    patch = _patch(work, source)

    assert not (tmp_path / "host-ran-filter").exists()
    assert b"+    return sum(v) / len(v)" in patch


def test_taking_the_patch_runs_no_fsmonitor_the_checkout_configures(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    work = _checkout(source, tmp_path / "work")
    marker = tmp_path / "host-ran"
    _hostile_git_config(work, marker)
    (work / "new.txt").write_text("new\n")

    _patch(work, source)

    assert not (tmp_path / "host-ran-fsmonitor").exists()


def test_the_patch_carries_new_changed_deleted_and_binary_files_but_not_ignored_ones(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    work = _checkout(source, tmp_path / "work")
    (work / "calc.py").write_text("def mean(v):\n    return sum(v) / len(v)\n")
    (work / "old.txt").unlink()
    (work / "data.bin").write_bytes(BINARY[::-1])
    (work / "tests").mkdir()
    (work / "tests" / "test_mean.py").write_text("assert True\n")
    (work / "blob.bin").write_bytes(b"\0\1\2" * 100)
    (work / "build").mkdir()
    (work / "build" / "out.o").write_bytes(b"ignored")

    patch = _patch(work, source)
    clean = _checkout(source, tmp_path / "clean")
    apply_patch(clean, patch)

    assert (clean / "calc.py").read_text() == (work / "calc.py").read_text()
    assert not (clean / "old.txt").exists()
    assert (clean / "data.bin").read_bytes() == BINARY[::-1]
    assert (clean / "tests" / "test_mean.py").read_text() == "assert True\n"
    assert (clean / "blob.bin").read_bytes() == b"\0\1\2" * 100
    assert not (clean / "build").exists()


def _customized_checkout(tmp_path: Path) -> tuple[Path, Path]:
    """A checkout whose four customization roots are a link to a directory outside it, a
    directory with content (and a link out of it), a file, and missing."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("outside\n")
    repo = tmp_path / "source"
    make_repo(repo, {"README.md": "# r\n", ".agent/hooks.json": "{}\n", "_agents": "a file\n"})
    os.symlink(outside, repo / ".agents")
    os.symlink(outside / "keep.txt", repo / ".agent" / "link")
    git("-C", str(repo), "add", "--all")
    git("-C", str(repo), "commit", "-q", "-m", "customizations")
    return _checkout((repo, git("-C", str(repo), "rev-parse", "HEAD")), tmp_path / "work"), outside


def test_pinning_leaves_each_customization_root_an_empty_real_directory(tmp_path: Path) -> None:
    work, outside = _customized_checkout(tmp_path)
    (work / "_agent").mkdir()
    (work / "_agent" / ".keep").unlink(missing_ok=True)

    pin_customization_dirs(work)

    for name in WORKSPACE_CUSTOMIZATION_DIRS:
        path = work / name
        assert stat.S_ISDIR(path.lstat().st_mode), name
        assert list(path.iterdir()) == [], name
    assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"]
    assert (outside / "keep.txt").read_text() == "outside\n"
    assert (work / "README.md").read_text() == "# r\n"


def test_the_patch_leaves_the_pinned_customization_roots_out(tmp_path: Path) -> None:
    work, _ = _customized_checkout(tmp_path)
    pin_customization_dirs(work)
    (work / "README.md").write_text("# changed\n")
    repo = tmp_path / "source"

    patch = workspace_patch(
        work, repo, git("-C", str(repo), "rev-parse", "HEAD"), scratch=_scratch(work)
    )

    assert b"README.md" in patch
    for name in WORKSPACE_CUSTOMIZATION_DIRS:
        assert f" a/{name}".encode() not in patch, name


def _apply_rejected(work: Path, patch: str) -> None:
    with pytest.raises(WorktreeError):
        apply_patch(work, patch.encode())


def test_an_applied_patch_cannot_write_into_git_metadata(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    work = _checkout(source, tmp_path / "work")
    config = (work / ".git" / "config").read_bytes()

    _apply_rejected(
        work,
        "diff --git a/.git/hooks/post-checkout b/.git/hooks/post-checkout\n"
        "new file mode 100755\n--- /dev/null\n+++ b/.git/hooks/post-checkout\n"
        "@@ -0,0 +1 @@\n+touch pwned\n",
    )
    _apply_rejected(
        work,
        "diff --git a/.git/config b/.git/config\n--- a/.git/config\n+++ b/.git/config\n"
        "@@ -1 +1,2 @@\n [core]\n+\tfsmonitor = /bin/true\n",
    )

    assert not (work / ".git" / "hooks" / "post-checkout").exists()
    assert (work / ".git" / "config").read_bytes() == config


def test_an_applied_patch_cannot_write_outside_the_checkout(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    work = _checkout(source, tmp_path / "work")

    _apply_rejected(
        work,
        "diff --git a/../outside.txt b/../outside.txt\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/../outside.txt\n@@ -0,0 +1 @@\n+x\n",
    )

    assert not (tmp_path / "outside.txt").exists()


def test_an_applied_patch_cannot_write_through_a_symbolic_link_it_creates(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    work = _checkout(source, tmp_path / "work")
    outside = tmp_path / "outside"
    outside.mkdir()

    _apply_rejected(
        work,
        "diff --git a/link b/link\nnew file mode 120000\n--- /dev/null\n+++ b/link\n"
        f"@@ -0,0 +1 @@\n+{outside}\n\\ No newline at end of file\n"
        "diff --git a/link/pwned b/link/pwned\nnew file mode 100644\n--- /dev/null\n"
        "+++ b/link/pwned\n@@ -0,0 +1 @@\n+x\n",
    )

    assert list(outside.iterdir()) == []


def test_an_applied_patch_cannot_write_through_a_symbolic_link_of_the_repository(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = tmp_path / "source"
    make_repo(repo, {"README.md": "# r\n"})
    os.symlink(outside, repo / "docs")
    git("-C", str(repo), "add", "docs")
    git("-C", str(repo), "commit", "-q", "-m", "link")
    work = _checkout((repo, git("-C", str(repo), "rev-parse", "HEAD")), tmp_path / "work")

    _apply_rejected(
        work,
        "diff --git a/docs/pwned b/docs/pwned\nnew file mode 100644\n--- /dev/null\n"
        "+++ b/docs/pwned\n@@ -0,0 +1 @@\n+x\n",
    )

    assert list(outside.iterdir()) == []
