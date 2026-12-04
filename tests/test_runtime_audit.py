"""Static evidence audit of a Classification that needs an unavailable platform."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from kibitzbot.phases import AuditStatus
from kibitzbot.runtime.audit import static_evidence_audit
from kibitzbot.runtime.execution import ExecRecord
from kibitzbot.testing.fake_runner import classification_verdict

VERDICT = dataclasses.replace(
    classification_verdict(),
    needs_reproduction=True,
    static_findings="Saving goes through WinRegistry.write, which only exists on Windows.",
    code_refs=("src/app/Store.java:42", "src/app/WinRegistry.java#write"),
)


def _read(path: str, state: str = "DONE") -> dict[str, Any]:
    return {
        "step_type": "tool",
        "tool_name": "read_file",
        "state": state,
        "tool_info": {"name": "read_file", "parameters": {"Path": path}},
    }


def _exec(
    command: str,
    cwd: str = ".",
    *,
    exit_code: int | None = 0,
    stdout: str = "class WinRegistry {}\n",
    stderr: str = "",
) -> ExecRecord:
    return ExecRecord(
        command, cwd, exit_code, exit_code is None, stdout, stderr, 0.1, "2026-12-03T00:00:00+00:00"
    )


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "Store.java").write_text("class Store {}\n")
    (tmp_path / "src" / "app" / "WinRegistry.java").write_text("class WinRegistry {}\n")
    return tmp_path


def test_passes_when_every_ref_exists_and_was_read(worktree: Path) -> None:
    result = static_evidence_audit(
        VERDICT,
        worktree,
        [_read("/work/src/app/Store.java")],
        [_exec("sed -n 1,80p WinRegistry.java", cwd="src/app")],
    )

    assert result.status is AuditStatus.PASSED
    assert result.problems == ()


@pytest.mark.parametrize(
    "command",
    [
        "grep -n write src/app/WinRegistry.java",
        "ls src/app && cat src/app/WinRegistry.java",
        "git show HEAD:src/app/WinRegistry.java | head -40",
        "git -C . blame src/app/WinRegistry.java",
        "git grep -n write -- src/app/WinRegistry.java",
        "git cat-file -p HEAD:src/app/WinRegistry.java",
        "git log -p -- src/app/WinRegistry.java",
        "git log -L 1,5:src/app/WinRegistry.java",
        "git diff HEAD~1 -- src/app/WinRegistry.java",
        # Short options combine (-in is -i -n); an option taking a value takes the rest of
        # its word or the next word, which is no option of its own.
        "git grep -in write -- src/app/WinRegistry.java",
        "git grep -A3 -n write -- src/app/WinRegistry.java",
        "git grep -C2 -m 1 write -- src/app/WinRegistry.java",
        "git grep -n -e -l -- src/app/WinRegistry.java",
        "git log -pw -- src/app/WinRegistry.java",
        "git log -wp -- src/app/WinRegistry.java",
        "git diff -S -s -- src/app/WinRegistry.java",
    ],
)
def test_a_command_reading_the_file_counts_as_reading_it(worktree: Path, command: str) -> None:
    result = static_evidence_audit(
        VERDICT, worktree, [_read("/work/src/app/Store.java")], [_exec(command)]
    )

    assert result.status is AuditStatus.PASSED, result.problems


@pytest.mark.parametrize(
    "command",
    [
        "ls -l src/app/WinRegistry.java",
        "stat src/app/WinRegistry.java",
        "test -f src/app/WinRegistry.java && echo present",
        "find src/app/WinRegistry.java -newer src/app/Store.java",
        "git log -- src/app/WinRegistry.java",
        "git log --oneline --stat -- src/app/WinRegistry.java",
        "git diff --name-only -- src/app/WinRegistry.java",
        "git diff --stat HEAD~1 -- src/app/WinRegistry.java",
        "git cat-file -t HEAD:src/app/WinRegistry.java",
        "git grep -l write -- src/app/WinRegistry.java",
        "git grep -il write -- src/app/WinRegistry.java",
        "git grep -lc write -- src/app/WinRegistry.java",
        "git grep -qi write -- src/app/WinRegistry.java",
        "git grep -nL write -- src/app/WinRegistry.java",
        "git diff -ws -- src/app/WinRegistry.java",
        "git show -ws HEAD -- src/app/WinRegistry.java",
        "git rev-parse HEAD:src/app/WinRegistry.java",
        "wc -l src/app/WinRegistry.java",
    ],
)
def test_listing_or_inspecting_the_file_does_not_count_as_reading_it(
    worktree: Path, command: str
) -> None:
    result = static_evidence_audit(
        VERDICT, worktree, [_read("/work/src/app/Store.java")], [_exec(command)]
    )

    assert result.status is AuditStatus.FAILED
    assert result.problems == (
        "code ref 'src/app/WinRegistry.java#write' was not read in this phase",
    )


@pytest.mark.parametrize(
    "record",
    [
        _exec("cat src/app/WinRegistry.java", exit_code=1, stdout="", stderr="cat: denied"),
        _exec("cat src/app/WinRegistry.java | head", exit_code=None, stdout=""),
        _exec("grep -n nothing src/app/WinRegistry.java", exit_code=1, stdout=""),
        _exec("git diff -- src/app/WinRegistry.java", stdout=""),
    ],
)
def test_a_record_that_failed_or_showed_nothing_does_not_count_as_reading(
    worktree: Path, record: ExecRecord
) -> None:
    result = static_evidence_audit(VERDICT, worktree, [_read("/work/src/app/Store.java")], [record])

    assert result.status is AuditStatus.FAILED
    assert result.problems == (
        "code ref 'src/app/WinRegistry.java#write' was not read in this phase",
    )


@pytest.mark.parametrize(
    ("change", "steps", "records", "problem"),
    [
        (
            {"code_refs": ()},
            [],
            [],
            "code_refs is empty",
        ),
        (
            {"static_findings": "  "},
            [_read("/work/src/app/Store.java"), _read("/work/src/app/WinRegistry.java")],
            [],
            "static_findings is empty",
        ),
        (
            {"code_refs": ("src/app/Missing.java:3",)},
            [_read("/work/src/app/Missing.java")],
            [],
            "names no file in the worktree",
        ),
        (
            {"code_refs": ("../outside.txt",)},
            [],
            [],
            "names no file in the worktree",
        ),
        (
            {},
            [_read("/work/src/app/Store.java")],
            [_exec("ls src/app")],
            "'src/app/WinRegistry.java#write' was not read",
        ),
        (
            {},
            [_read("/work/src/app/Store.java"), _read("/work/src/app/WinRegistry.java", "ERROR")],
            [_exec("cat src/app/WinRegistry.java.bak")],
            "'src/app/WinRegistry.java#write' was not read",
        ),
    ],
)
def test_fails_when_evidence_is_missing(
    worktree: Path,
    change: dict[str, Any],
    steps: list[Any],
    records: list[ExecRecord],
    problem: str,
) -> None:
    verdict = dataclasses.replace(VERDICT, **change)

    result = static_evidence_audit(verdict, worktree, steps, records)

    assert result.status is AuditStatus.FAILED
    assert any(problem in p for p in result.problems), result.problems
