"""Issue workflow: drives one triage job through its phases and the issue state machine.

New issue lifecycle::

    queued -> classifying -+-> closed-duplicate                (duplicate of a named issue)
                           +-> reported                        (no reproduction needed)
                           +-> reported | failed               (reproduction needed, profile
                           |                                     has no executable platform:
                           |                                     platform_unavailable report
                           |                                     only if the static evidence
                           |                                     audit passed)
                           +-> reproducing -+-> reported       (reproduced / not_reproduced /
                                            |                    platform_unavailable)
                                            +-> needs-info
    any phase failure -> failed, or back to queued for auth_failed / quota_exhausted

Each phase's Verdict is stored as it completes, so a job that is re-queued or interrupted
by a restart resumes at the first phase without a Verdict, continuing the issue's stored
conversation. Writes are planned during the run and published only when the job ends
without failure; a failed job produces no write and no Draft.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from kibitzbot.context import RunContext
from kibitzbot.drafts import DraftPublisher, PhaseRecord, WriteKind, WriteOp, render_draft
from kibitzbot.github import GitHubApp
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import NEEDS_INFO, ProjectProfile
from kibitzbot.runner import PhaseRunner, SessionRef
from kibitzbot.store import Job, RunRow, Store
from kibitzbot.verdict import (
    ClassificationVerdict,
    FollowUpVerdict,
    Primary,
    ReproductionOutcome,
    ReproductionVerdict,
    Verdict,
    parse_verdict,
    schema_for,
    validation_errors,
)
from kibitzbot.workflow_state import IssueState


class Disposition(StrEnum):
    REQUEUE = "requeue"
    """The event is not finished: the job goes back to the queue, the session is kept."""
    FAIL = "fail"
    """The issue becomes ``failed``; ``retry`` runs it again."""


def failure_disposition(error_kind: ErrorKind) -> Disposition:
    """Whether a failed phase ends the event: the single decision point for phase failures.

    Quota-exhaustion detection for other error kinds belongs here too: an error judged to
    be exhaustion is handled like ``quota_exhausted``.
    """
    if error_kind in (ErrorKind.AUTH_FAILED, ErrorKind.QUOTA_EXHAUSTED):
        return Disposition.REQUEUE
    return Disposition.FAIL


@dataclass(frozen=True, slots=True)
class JobOutcome:
    requeued: bool
    result: str


@dataclass(frozen=True, slots=True)
class _Done:
    verdict: Verdict
    audit: AuditStatus | None


@dataclass(frozen=True, slots=True)
class _Stopped:
    outcome: JobOutcome


class TriageWorkflow:
    def __init__(
        self,
        store: Store,
        github: GitHubApp,
        runner: PhaseRunner,
        publisher: DraftPublisher,
        clone_pool: Path,
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._github = github
        self._runner = runner
        self._publisher = publisher
        self._clone_pool = clone_pool
        self._clock = clock

    def run(self, job: Job, profile: ProjectProfile) -> JobOutcome:
        snapshot = self._github.issue(job.repo, job.number)
        if not snapshot.open or snapshot.is_pull_request:
            with self._store.transaction():
                self._store.set_state(job.repo, job.number, IssueState.SKIPPED, self._clock())
                self._store.finish_job(job.id, "issue closed before triage", self._clock())
            return JobOutcome(False, "issue closed before triage")
        issue = snapshot.issue
        ctx = RunContext.live(
            job.repo,
            self._github.default_branch_head(job.repo),
            self._clone_pool.joinpath(*job.repo.split("/")),
        )
        done = self._store.completed_runs(job.id)
        records: list[PhaseRecord] = []
        writes = [WriteOp(WriteKind.REACTION, {"content": "eyes"})]

        step = self._phase(job, ctx, issue, Phase.CLASSIFICATION, profile, done)
        if isinstance(step, _Stopped):
            return step.outcome
        classification = cast(ClassificationVerdict, step.verdict)
        records.append(_record(Phase.CLASSIFICATION, step))
        report = _report_base(classification)
        labels = [profile.label_for(classification.primary.value)]

        if classification.primary is Primary.DUPLICATE and classification.duplicate_of > 0:
            final = IssueState.CLOSED_DUPLICATE
            comment = {
                **report,
                "kind": "duplicate",
                "duplicate_of": classification.duplicate_of,
                "fixed_in": classification.fixed_in,
            }
        elif classification.needs_reproduction and profile.has_executable_platform:
            step = self._phase(job, ctx, issue, Phase.REPRODUCTION, profile, done)
            if isinstance(step, _Stopped):
                return step.outcome
            reproduction = cast(ReproductionVerdict, step.verdict)
            records.append(_record(Phase.REPRODUCTION, step))
            final, comment = _reproduction_report(report, reproduction, step.audit)
            if final is IssueState.NEEDS_INFO:
                labels.append(profile.label_for(NEEDS_INFO))
        elif classification.needs_reproduction:
            if step.audit is not AuditStatus.PASSED:
                return self._fail(job, "classification: static evidence audit did not pass")
            final = IssueState.REPORTED
            comment = {
                **report,
                "kind": "platform_unavailable",
                "source": "classification",
                "required_platforms": [p.value for p in profile.reproduction_platforms],
                "static_findings": classification.static_findings,
                "code_refs": list(classification.code_refs),
            }
        else:
            final = IssueState.REPORTED
            comment = {**report, "kind": "classification"}

        mapped = [label for label in labels if label is not None]
        if mapped:
            writes.append(WriteOp(WriteKind.LABELS, {"labels": mapped}))
        writes.append(WriteOp(WriteKind.COMMENT, comment))
        if final is IssueState.CLOSED_DUPLICATE:
            writes.append(WriteOp(WriteKind.CLOSE, {"state_reason": "duplicate"}))
        self._publish(job, issue, final, records, writes)
        return JobOutcome(False, final.value)

    def _phase(
        self,
        job: Job,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        done: dict[Phase, RunRow],
    ) -> _Done | _Stopped:
        if phase in done:
            row = done[phase]
            return _Done(parse_verdict(phase, row.verdict), row.audit)
        state = IssueState.CLASSIFYING if phase is Phase.CLASSIFICATION else IssueState.REPRODUCING
        self._store.set_state(job.repo, job.number, state, self._clock())
        record = self._store.get_issue(job.repo, job.number)
        session = SessionRef(record.conversation_id, record.cumulative) if record else SessionRef()
        run_id = self._store.start_run(
            job, phase, profile.model_for(phase), session.conversation_id, self._clock()
        )
        outcome = self._runner.run(ctx, issue, phase, profile, session)
        result = outcome.result
        if result is not None and result.conversation_id:
            self._store.save_session(
                job.repo,
                job.number,
                result.conversation_id,
                result.cumulative or session.cumulative,
            )
        verdict = result.verdict if result is not None else None
        error_kind = outcome.error_kind
        note = None
        verdict_data = None
        if error_kind is None:
            problems = _schema_problems(phase, verdict)
            if problems:
                error_kind = ErrorKind.SCHEMA_INVALID
                note = "; ".join(problems)
            else:
                verdict_data = _as_json(cast(Verdict, verdict))
        self._store.finish_run(
            run_id,
            self._clock(),
            error_kind=error_kind,
            audit=outcome.audit,
            verdict=verdict_data,
            conversation_id=result.conversation_id if result else None,
            usage_delta=result.usage_delta if result else None,
            exec_log_ref=outcome.exec_log_ref,
            note=note,
        )
        if error_kind is not None:
            return _Stopped(self._settle(job, phase, error_kind))
        return _Done(cast(Verdict, verdict), outcome.audit)

    def _settle(self, job: Job, phase: Phase, error_kind: ErrorKind) -> JobOutcome:
        reason = f"{phase.value}: {error_kind.value}"
        if failure_disposition(error_kind) is Disposition.REQUEUE:
            with self._store.transaction():
                self._store.set_state(
                    job.repo, job.number, IssueState.QUEUED, self._clock(), last_error=reason
                )
                self._store.requeue_job(job.id, reason)
            return JobOutcome(True, reason)
        return self._fail(job, reason)

    def _fail(self, job: Job, reason: str) -> JobOutcome:
        with self._store.transaction():
            self._store.set_state(
                job.repo, job.number, IssueState.FAILED, self._clock(), last_error=reason
            )
            self._store.finish_job(job.id, f"failed: {reason}", self._clock())
        return JobOutcome(False, f"failed: {reason}")

    def _publish(
        self,
        job: Job,
        issue: Issue,
        final: IssueState,
        records: list[PhaseRecord],
        writes: list[WriteOp],
    ) -> None:
        existing = self._store.draft_for(job.repo, job.number)
        body = render_draft(
            job.repo,
            job.number,
            issue.title,
            f"triage run (job {job.id})",
            final.value,
            records,
            writes,
        )
        shadow, comment_id = self._publisher.post(existing, job.repo, job.number, body)
        now = self._clock()
        with self._store.transaction():
            self._store.record_draft_post(
                job, shadow, comment_id, [(op.kind.value, op.payload) for op in writes], now
            )
            self._store.set_state(job.repo, job.number, final, now)
            self._store.finish_job(job.id, final.value, now)


def _record(phase: Phase, step: _Done) -> PhaseRecord:
    return PhaseRecord(phase, _as_json(step.verdict), step.audit)


def _report_base(classification: ClassificationVerdict) -> dict[str, Any]:
    return {
        "primary": classification.primary.value,
        "priority": classification.priority.value,
        "reply_language": classification.reply_language,
        "explanation": classification.explanation,
    }


def _reproduction_report(
    report: dict[str, Any], verdict: ReproductionVerdict, audit: AuditStatus | None
) -> tuple[IssueState, dict[str, Any]]:
    if verdict.outcome is ReproductionOutcome.NEEDS_INFO:
        return IssueState.NEEDS_INFO, {
            **report,
            "kind": "needs_info",
            "missing_info": list(verdict.missing_info),
            "reproduction_explanation": verdict.explanation,
        }
    if verdict.outcome is ReproductionOutcome.PLATFORM_UNAVAILABLE:
        return IssueState.REPORTED, {
            **report,
            "kind": "platform_unavailable",
            "source": "reproduction",
            "required_platforms": [verdict.required_platform],
            "static_findings": verdict.static_findings,
            "reproduction_explanation": verdict.explanation,
        }
    return IssueState.REPORTED, {
        **report,
        "kind": "reproduction",
        "outcome": verdict.outcome.value,
        "audit": audit.value if audit else None,
        "summary": verdict.summary,
        "commands": [dataclasses.asdict(c) for c in verdict.commands],
        "reproduction_explanation": verdict.explanation,
    }


def _as_json(verdict: Verdict) -> dict[str, Any]:
    return json.loads(json.dumps(dataclasses.asdict(verdict)))


_VERDICT_TYPES: dict[Phase, type] = {
    Phase.CLASSIFICATION: ClassificationVerdict,
    Phase.REPRODUCTION: ReproductionVerdict,
    Phase.FOLLOW_UP: FollowUpVerdict,
}


def _schema_problems(phase: Phase, verdict: Verdict | None) -> list[str]:
    """Why the Verdict is unusable for ``phase``: wrong type or schema violations."""
    if not isinstance(verdict, _VERDICT_TYPES[phase]):
        return [f"{type(verdict).__name__} is not a {phase.value} Verdict"]
    return validation_errors(schema_for(phase), _as_json(cast(Verdict, verdict)))
