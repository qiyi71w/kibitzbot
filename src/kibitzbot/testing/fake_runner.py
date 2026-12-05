"""Workflow fake runner: replays scripted ``PhaseOutcome`` values in order.

Script one entry per expected phase call; a call for a different phase than the next
entry, or a call after the script is used up, fails the test. ``calls`` records what the
code under test asked for. The builders below produce the three kinds of outcome a
workflow has to handle: success, audit failure (downgraded Verdict) and phase failure.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from kibitzbot.context import RunContext
from kibitzbot.harness import PhaseResult, SessionUsage, TokenUsage
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import ProjectProfile
from kibitzbot.runner import PhaseOutcome, SessionRef
from kibitzbot.verdict import (
    ClassificationVerdict,
    FollowUpVerdict,
    MaintainerStop,
    Primary,
    Priority,
    ReproductionCommand,
    ReproductionOutcome,
    ReproductionVerdict,
    Verdict,
    downgrade_unaudited,
)

FAKE_CONVERSATION_ID = "fake-conversation"


@dataclass(frozen=True, slots=True)
class RunnerCall:
    ctx: RunContext
    issue: Issue
    phase: Phase
    profile: ProjectProfile
    session_ref: SessionRef


class FakePhaseRunner:
    def __init__(self, script: Iterable[tuple[Phase, PhaseOutcome]]) -> None:
        self._script = list(script)
        self.calls: list[RunnerCall] = []

    def run(
        self,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        session_ref: SessionRef,
    ) -> PhaseOutcome:
        self.calls.append(RunnerCall(ctx, issue, phase, profile, session_ref))
        if not self._script:
            raise AssertionError(f"unscripted {phase} call: script is used up")
        expected, outcome = self._script.pop(0)
        if phase is not expected:
            raise AssertionError(f"expected a {expected} call, got {phase}")
        return outcome

    @property
    def remaining(self) -> int:
        return len(self._script)


def _result(
    verdict: Verdict | None, error_kind: ErrorKind | None, usage: SessionUsage | None
) -> PhaseResult:
    return PhaseResult(
        verdict=verdict,
        conversation_id=FAKE_CONVERSATION_ID,
        usage_delta=usage,
        cumulative=usage,
        duration=usage.duration_seconds if usage else 0.0,
        soft_denials=(),
        error_kind=error_kind,
    )


def succeeded(
    verdict: Verdict,
    *,
    audit: AuditStatus = AuditStatus.NOT_APPLICABLE,
    usage: SessionUsage | None = None,
    exec_log_ref: str | None = None,
) -> PhaseOutcome:
    """A phase that returned ``verdict`` and passed (or did not need) its audit."""
    if audit is AuditStatus.FAILED:
        raise ValueError("use audit_failed() for a failed audit")
    return PhaseOutcome(_result(verdict, None, usage), audit, exec_log_ref, None)


def audit_failed(
    verdict: ReproductionVerdict,
    *,
    usage: SessionUsage | None = None,
    exec_log_ref: str | None = "fake-exec-log",
) -> PhaseOutcome:
    """A Reproduction whose claims the execution log did not confirm: not a failure."""
    return PhaseOutcome(
        _result(downgrade_unaudited(verdict), None, usage),
        AuditStatus.FAILED,
        exec_log_ref,
        None,
    )


def failed(error_kind: ErrorKind, *, usage: SessionUsage | None = None) -> PhaseOutcome:
    """A failed phase: a Harness error kind, or ``runtime_error`` with no Harness result."""
    if error_kind is ErrorKind.RUNTIME_ERROR:
        return PhaseOutcome(None, AuditStatus.NOT_APPLICABLE, None, error_kind)
    return PhaseOutcome(
        _result(None, error_kind, usage), AuditStatus.NOT_APPLICABLE, None, error_kind
    )


def session_usage(total_tokens: int = 1000, duration_seconds: float = 30.0) -> SessionUsage:
    return SessionUsage(
        usage=TokenUsage(input_tokens=total_tokens, total_tokens=total_tokens),
        duration_seconds=duration_seconds,
        num_turns=1,
    )


def classification_verdict(**changes: Any) -> ClassificationVerdict:
    base = ClassificationVerdict(
        primary=Primary.BUG,
        rationale="The cited parser rejects valid input.",
        duplicate_of=0,
        fixed_in="",
        priority=Priority.P2,
        needs_reproduction=True,
        reproduction_plan="Run the parser test with the reporter's input.",
        reply_language="en",
        code_refs=("src/parser.py:parse",),
        explanation="Thanks for the report; this looks like a parser bug.",
        static_findings="",
    )
    return dataclasses.replace(base, **changes)


def reproduction_verdict(**changes: Any) -> ReproductionVerdict:
    base = ReproductionVerdict(
        outcome=ReproductionOutcome.REPRODUCED,
        summary="The parser raises on the reporter's input.",
        observed="ValueError: bad token",
        expected="The input parses.",
        commands=(
            ReproductionCommand(
                command="python -m pytest tests/test_parser.py",
                exit_code=1,
                output_excerpt="ValueError: bad token",
            ),
        ),
        suspected_location=("src/parser.py:parse",),
        unable_reason="",
        required_platform="",
        static_findings="",
        missing_info=(),
        explanation="I reproduced the error on the current default branch.",
    )
    return dataclasses.replace(base, **changes)


def follow_up_verdict(**changes: Any) -> FollowUpVerdict:
    base = FollowUpVerdict(
        reply_needed=False,
        explanation="",
        classification_change=None,
        rerun_reproduction=False,
        maintainer_stop=MaintainerStop.NONE,
        stop_source_comment_id=0,
        stop_quote="",
        recorded_context=(),
    )
    return dataclasses.replace(base, **changes)
