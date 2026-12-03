"""Example use of the workflow fake runner: replaying the three kinds of PhaseOutcome.

The ``triage`` function stands in for workflow code above the Phase runner; real workflow
tests drive the real workflow the same way.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from kibitzbot.context import RunContext
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import Platform, ProjectProfile, WriteStage
from kibitzbot.runner import PhaseOutcome, PhaseRunner, SessionRef
from kibitzbot.testing.fake_runner import (
    FakePhaseRunner,
    audit_failed,
    classification_verdict,
    failed,
    reproduction_verdict,
    succeeded,
)
from kibitzbot.verdict import ReproductionOutcome, ReproductionVerdict

CTX = RunContext.live("example/calc", "0" * 64, Path("/pool/example-calc"))
ISSUE = Issue(7, "mean() is wrong", "mean([2, 4]) returns 6", "reporter", datetime.now(UTC))
PROFILE = ProjectProfile(
    repo="example/calc",
    exec_image="images/calc/Dockerfile",
    reproduction_platforms=(Platform.LINUX,),
    label_map={"bug": "bug"},
    write_stage=WriteStage.SHADOW,
)


def triage(runner: PhaseRunner) -> tuple[str, PhaseOutcome]:
    """Classification, then Reproduction when asked for; stop at the first failure."""
    first = runner.run(CTX, ISSUE, Phase.CLASSIFICATION, PROFILE, SessionRef())
    if first.failed:
        return "failed", first
    assert first.result is not None
    if not first.result.verdict.needs_reproduction:
        return "reported", first
    session = SessionRef(first.result.conversation_id, first.result.cumulative)
    second = runner.run(CTX, ISSUE, Phase.REPRODUCTION, PROFILE, session)
    return ("failed" if second.failed else "reported"), second


def test_success_runs_both_phases_and_reports() -> None:
    runner = FakePhaseRunner(
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED)),
        ]
    )

    state, outcome = triage(runner)

    assert state == "reported"
    assert outcome.result.verdict.outcome is ReproductionOutcome.REPRODUCED
    assert runner.calls[1].session_ref.conversation_id == "fake-conversation"
    assert runner.remaining == 0


def test_failed_audit_is_not_a_failure_but_downgrades_the_verdict() -> None:
    runner = FakePhaseRunner(
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, audit_failed(reproduction_verdict())),
        ]
    )

    state, outcome = triage(runner)

    assert state == "reported"
    assert outcome.audit is AuditStatus.FAILED
    assert outcome.error_kind is None
    assert isinstance(outcome.result.verdict, ReproductionVerdict)
    assert outcome.result.verdict.outcome is ReproductionOutcome.NOT_REPRODUCED


@pytest.mark.parametrize("error_kind", [ErrorKind.SOFT_DENIED, ErrorKind.RUNTIME_ERROR])
def test_phase_failure_stops_the_workflow(error_kind: ErrorKind) -> None:
    runner = FakePhaseRunner([(Phase.CLASSIFICATION, failed(error_kind))])

    state, outcome = triage(runner)

    assert state == "failed"
    assert outcome.error_kind is error_kind
    assert [c.phase for c in runner.calls] == [Phase.CLASSIFICATION]


def test_unexpected_phase_call_fails_the_test() -> None:
    runner = FakePhaseRunner([(Phase.REPRODUCTION, succeeded(reproduction_verdict()))])

    with pytest.raises(AssertionError, match="expected a reproduction call"):
        triage(runner)
