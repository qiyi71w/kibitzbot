"""Reproduction audit: claimed commands against the execution record, and against re-runs."""

from __future__ import annotations

import dataclasses

import pytest

from kibitzbot.phases import AuditStatus
from kibitzbot.runtime.audit import Claim, execution_audit, rerun_audit
from kibitzbot.runtime.execution import Captured, ExecRecord
from kibitzbot.testing.fake_runner import reproduction_verdict
from kibitzbot.verdict import ReproductionCommand, ReproductionOutcome

TEST = "mvn -B -q -Dtest=KomiTest test"
ASSERTION = (
    "[ERROR] Tests run: 1, Failures: 1\n"
    "[ERROR] KomiTest.foxKomi:12 expected: <0.5> but was: <50.0>\n"
    "[INFO] BUILD FAILURE\n"
)
X11 = (
    "[ERROR] KomiTest.foxKomi:9 » HeadlessException\n"
    "Can't connect to X11 window server using ':0' as the value of the DISPLAY variable.\n"
    "[INFO] BUILD FAILURE\n"
)
EXCERPT = "KomiTest.foxKomi:12 expected: <0.5> but was: <50.0>\n\n  BUILD FAILURE"


def _record(command: str = TEST, exit_code: int | None = 1, stdout: str = ASSERTION) -> ExecRecord:
    return ExecRecord(command, ".", exit_code, False, stdout, "", 12.5, "2026-12-03T00:00:00+00:00")


def _claim(command: str = TEST, exit_code: int = 1, excerpt: str = EXCERPT) -> ReproductionCommand:
    return ReproductionCommand(command=command, exit_code=exit_code, output_excerpt=excerpt)


def _verdict(*commands: ReproductionCommand, outcome=ReproductionOutcome.REPRODUCED):
    return reproduction_verdict(outcome=outcome, commands=commands)


def test_claims_found_in_the_record_pass_and_are_listed_for_the_rerun() -> None:
    records = [
        _record("cd sub && mvn -q compile", 0, "compiled"),
        _record(),
    ]
    verdict = _verdict(_claim())

    result = execution_audit(verdict, records)

    assert result.status is AuditStatus.PASSED
    assert result.rerun == (Claim(TEST, ".", 1, EXCERPT),)


def test_a_command_run_several_times_passes_when_one_run_matches() -> None:
    records = [_record(stdout=X11), _record()]

    result = execution_audit(_verdict(_claim()), records)

    assert result.status is AuditStatus.PASSED


@pytest.mark.parametrize(
    ("claims", "records", "problem"),
    [
        pytest.param(
            [_claim(excerpt=EXCERPT + "\nTests run: 3, Failures: 0")],
            [_record()],
            "excerpt line 'Tests run: 3, Failures: 0' is not in its output",
            id="excerpt-line-missing",
        ),
        pytest.param(
            [_claim(exit_code=0)],
            [_record()],
            "exit code 0 claimed, the record has 1",
            id="exit-code-differs",
        ),
        pytest.param(
            [_claim()],
            [_record(stdout=X11)],
            "excerpt line 'KomiTest.foxKomi:12 expected: <0.5> but was: <50.0>' is not in its "
            "output",
            id="same-exit-1-x11-error-not-assertion",
        ),
        pytest.param(
            [_claim()],
            [_record(exit_code=None)],
            "exit code 1 claimed, the record has None",
            id="timed-out",
        ),
        pytest.param(
            [_claim(command="mvn -B -Dtest=KomiTest test")],
            [_record()],
            "command 1 is not in the execution record",
            id="command-never-ran",
        ),
        pytest.param(
            [_claim()],
            [],
            "command 1 is not in the execution record",
            id="no-execution-record",
        ),
        pytest.param(
            [],
            [_record()],
            "no command supports the reproduction",
            id="no-claimed-command",
        ),
        pytest.param(
            [_claim(excerpt="  \n")],
            [_record()],
            "no output excerpt supports the reproduction",
            id="exit-code-only",
        ),
    ],
)
def test_unconfirmed_reproduction_claims_fail(
    claims: list[ReproductionCommand], records: list[ExecRecord], problem: str
) -> None:
    result = execution_audit(_verdict(*claims), records)

    assert result.status is AuditStatus.FAILED
    assert any(problem in p for p in result.problems), result.problems
    assert result.rerun == ()


def test_not_reproduced_claims_are_checked_but_not_rerun() -> None:
    passing = execution_audit(
        _verdict(_claim(), outcome=ReproductionOutcome.NOT_REPRODUCED), [_record()]
    )
    failing = execution_audit(
        _verdict(_claim(), outcome=ReproductionOutcome.NOT_REPRODUCED), [_record(stdout=X11)]
    )
    nothing_run = execution_audit(_verdict(outcome=ReproductionOutcome.NOT_REPRODUCED), [])

    assert (passing.status, passing.rerun) == (AuditStatus.PASSED, ())
    assert failing.status is AuditStatus.FAILED
    assert nothing_run.status is AuditStatus.PASSED


@pytest.mark.parametrize(
    "outcome", [ReproductionOutcome.PLATFORM_UNAVAILABLE, ReproductionOutcome.NEEDS_INFO]
)
def test_outcomes_without_commands_have_no_execution_audit(outcome: ReproductionOutcome) -> None:
    verdict = dataclasses.replace(_verdict(outcome=outcome), commands=())

    assert execution_audit(verdict, []).status is AuditStatus.NOT_APPLICABLE


def _run(exit_code: int | None, stdout: str, timed_out: bool = False) -> Captured:
    return Captured(exit_code, timed_out, stdout, "", 10.0)


@pytest.mark.parametrize(
    ("result", "status", "problem"),
    [
        (_run(1, ASSERTION), AuditStatus.PASSED, None),
        (_run(1, X11), AuditStatus.FAILED, "lacks excerpt line 'KomiTest.foxKomi:12"),
        (_run(0, ASSERTION), AuditStatus.FAILED, "exited 0, claimed 1"),
        (_run(None, "", timed_out=True), AuditStatus.FAILED, "timed out"),
    ],
    ids=["same-result", "x11-error-same-exit-code", "exit-code-differs", "timed-out"],
)
def test_rerun_must_give_the_same_exit_code_and_excerpt(
    result: Captured, status: AuditStatus, problem: str | None
) -> None:
    claims = [Claim("cd sub && mvn -q compile", ".", 0, ""), Claim(TEST, ".", 1, EXCERPT)]

    audit = rerun_audit(claims, [_run(0, "compiled"), result])

    assert audit.status is status
    if problem is not None:
        assert any(problem in p and "command 2" in p for p in audit.problems), audit.problems
