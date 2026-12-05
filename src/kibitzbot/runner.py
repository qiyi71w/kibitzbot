"""Phase runner seam: one phase of one issue, run end to end in its environment.

A Phase runner prepares the workspace and containers from ``RunContext.source``, builds
the prompt from the profile, picks the model, injects and saves back credentials and the
conversation, calls the Harness and audits the result. Workflow code depends only on
``PhaseRunner.run`` and ``PhaseOutcome``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from kibitzbot.context import RunContext
from kibitzbot.harness import PhaseResult, SessionUsage
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import ProjectProfile


@dataclass(frozen=True, slots=True)
class SessionRef:
    """The issue's Harness conversation so far; empty for the first phase."""

    conversation_id: str | None = None
    cumulative: SessionUsage | None = None


@dataclass(frozen=True, slots=True)
class PhaseOutcome:
    """What a phase produced.

    ``error_kind`` is the only authority on phase failure: when set, the phase failed and
    no GitHub write may follow from it. It copies ``result.error_kind`` for Harness
    failures and is ``runtime_error`` when preparing the run environment failed (then
    ``result`` may be ``None``).

    ``audit`` records the phase's evidence audit and never makes the phase fail. A failed
    Reproduction audit leaves ``error_kind`` empty, sets ``audit`` to ``failed`` and
    downgrades the Verdict's outcome to ``not_reproduced``
    (``kibitzbot.verdict.downgrade_unaudited``).
    """

    result: PhaseResult | None
    audit: AuditStatus
    exec_log_ref: str | None
    error_kind: ErrorKind | None

    def __post_init__(self) -> None:
        if self.error_kind is None and (self.result is None or self.result.verdict is None):
            raise ValueError("a successful PhaseOutcome needs a result with a verdict")
        if (
            self.result is not None
            and self.result.error_kind is not None
            and self.error_kind is not self.result.error_kind
        ):
            raise ValueError("a Harness failure must be copied into PhaseOutcome.error_kind")

    @property
    def failed(self) -> bool:
        return self.error_kind is not None


class PhaseRunner(Protocol):
    def run(
        self,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        session_ref: SessionRef,
    ) -> PhaseOutcome: ...
