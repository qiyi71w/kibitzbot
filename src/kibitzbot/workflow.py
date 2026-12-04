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
    any phase failure -> failed, or back to queued for auth_failed / quota_exhausted, or for
    any other error when the quota re-read right after it shows a pool at 0
    clone pool fetch failure (before any phase) -> failed

An issue marked never-close (reopened after kibitzbot closed it) is never closed again: a
duplicate Verdict on it ends ``reported`` and its close is refused.

Each run starts by fetching the default branch into the repository's clone in the clone
pool; the run is pinned to the fetched commit.

Each phase's Verdict is stored as it completes, so a job that is re-queued or interrupted
by a restart resumes at the first phase without a Verdict, continuing the issue's stored
conversation. Writes are planned during the run (the comment already rendered) and handed
to ``WritePublisher`` only when the job ends without failure; a failed job produces no
write and no Draft. A secret-scan finding at that point fails the job as well.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, cast

from kibitzbot.clone_pool import CloneError, ClonePool
from kibitzbot.context import RunContext
from kibitzbot.drafts import PhaseRecord, WriteKind, WriteOp
from kibitzbot.github import GitHubApp
from kibitzbot.harness.agy import QuotaReading
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import NEEDS_INFO, ProjectProfile
from kibitzbot.quota import exhausted
from kibitzbot.render import CommentStyle, render_comment, reply_language
from kibitzbot.runner import PhaseRunner, SessionRef
from kibitzbot.store import Job, RunRow, Store
from kibitzbot.verdict import (
    ClassificationVerdict,
    FollowUpVerdict,
    Primary,
    ReproductionOutcome,
    ReproductionVerdict,
    Verdict,
    outcome_problems,
    parse_verdict,
    schema_for,
    validation_errors,
)
from kibitzbot.workflow_state import IssueState
from kibitzbot.writes import EYES, WritePublisher

log = logging.getLogger(__name__)


class Disposition(StrEnum):
    REQUEUE = "requeue"
    """The event is not finished: the job goes back to the queue, the session is kept."""
    FAIL = "fail"
    """The issue becomes ``failed``; ``retry`` runs it again."""


def failure_disposition(error_kind: ErrorKind, recheck: QuotaReading | None = None) -> Disposition:
    """Whether a failed phase ends the event: the single decision point for phase failures.

    ``auth_failed`` and ``quota_exhausted`` never end it. Any other error kind ends it
    unless ``recheck``, the quota reading taken right after the failure, puts the failure
    down to the account: a Gemini pool at 0 (quota exhaustion, whatever the error text
    said) or a login failure.
    """
    if error_kind in (ErrorKind.AUTH_FAILED, ErrorKind.QUOTA_EXHAUSTED):
        return Disposition.REQUEUE
    if account_cause(recheck) is not None:
        return Disposition.REQUEUE
    return Disposition.FAIL


def account_cause(recheck: QuotaReading | None) -> str | None:
    """What ``recheck`` shows is wrong with the account, or ``None``."""
    if recheck is None:
        return None
    if recheck.error_kind is ErrorKind.AUTH_FAILED:
        return "login expired"
    empty = exhausted(recheck)
    if empty:
        return "quota exhausted: " + ", ".join(f"{pool.value} at 0%" for pool in empty)
    return None


class FailureWatch(Protocol):
    def phase_failed(self, error_kind: ErrorKind, where: str) -> QuotaReading | None:
        """Told about every failed phase before its disposition is decided; returns the
        quota reading taken right after the failure, if one was taken."""
        ...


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
        writes: WritePublisher,
        clones: ClonePool,
        clock: Callable[[], datetime],
        explanation_limit: int,
        failure_watch: FailureWatch,
    ) -> None:
        self._store = store
        self._github = github
        self._runner = runner
        self._writes = writes
        self._clones = clones
        self._clock = clock
        self._explanation_limit = explanation_limit
        self._watch = failure_watch

    def run(self, job: Job, profile: ProjectProfile) -> JobOutcome:
        snapshot = self._github.issue(job.repo, job.number)
        if not snapshot.open or snapshot.is_pull_request:
            with self._store.transaction():
                self._store.set_state(job.repo, job.number, IssueState.SKIPPED, self._clock())
                self._store.finish_job(job.id, "issue closed before triage", self._clock())
            return JobOutcome(False, "issue closed before triage")
        issue = snapshot.issue
        try:
            source, commit = self._clones.sync(job.repo, self._github.default_branch(job.repo))
        except CloneError as exc:
            return self._fail(job, f"clone pool: {exc}")
        ctx = RunContext.live(job.repo, commit, source)
        done = self._store.completed_runs(job.id)
        records: list[PhaseRecord] = []
        writes = [WriteOp(WriteKind.REACTION, {"content": EYES})]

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

        record = self._store.get_issue(job.repo, job.number)
        if final is IssueState.CLOSED_DUPLICATE and record is not None and record.no_close:
            final = IssueState.REPORTED
        style = CommentStyle(
            language=reply_language(profile.reply_language, classification.reply_language),
            reporter=issue.author,
            repo=job.repo,
            explanation_limit=self._explanation_limit,
        )
        mapped = [label for label in labels if label is not None]
        if mapped:
            writes.append(WriteOp(WriteKind.LABELS, {"labels": mapped}))
        writes.append(
            WriteOp(
                WriteKind.COMMENT,
                {"kind": comment["kind"], "body": render_comment(comment, style)},
            )
        )
        if classification.primary is Primary.DUPLICATE and classification.duplicate_of > 0:
            writes.append(WriteOp(WriteKind.CLOSE, {"state_reason": "duplicate"}))
        return self._publish(job, profile, issue, final, records, writes)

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
        disposition: Disposition = Disposition.FAIL
        cause: str | None = None
        if error_kind is not None:
            recheck = self._watch.phase_failed(error_kind, f"{job.repo}#{job.number} {phase.value}")
            disposition = failure_disposition(error_kind, recheck)
            if error_kind not in (ErrorKind.AUTH_FAILED, ErrorKind.QUOTA_EXHAUSTED):
                cause = account_cause(recheck)
            if cause is not None:
                # agy's error text for an exhausted quota is unknown; the run's agy log
                # holds it. Keep the occurrence findable.
                log.warning(
                    "job %s %s#%s %s: %s treated as %s",
                    job.id,
                    job.repo,
                    job.number,
                    phase.value,
                    error_kind.value,
                    cause,
                )
                note = "; ".join(filter(None, [note, f"treated as {cause}"]))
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
            return _Stopped(self._settle(job, phase, error_kind, disposition, cause))
        return _Done(cast(Verdict, verdict), outcome.audit)

    def _settle(
        self,
        job: Job,
        phase: Phase,
        error_kind: ErrorKind,
        disposition: Disposition,
        cause: str | None,
    ) -> JobOutcome:
        reason = f"{phase.value}: {error_kind.value}"
        if cause is not None:
            reason += f" ({cause})"
        if disposition is Disposition.REQUEUE:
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
        profile: ProjectProfile,
        issue: Issue,
        final: IssueState,
        records: list[PhaseRecord],
        writes: list[WriteOp],
    ) -> JobOutcome:
        result = self._writes.publish(
            job,
            profile,
            issue.title,
            f"triage run (job {job.id})",
            final.value,
            records,
            writes,
        )
        if result.blocked is not None:
            return self._fail(job, result.blocked)
        now = self._clock()
        with self._store.transaction():
            self._store.set_state(job.repo, job.number, final, now)
            self._store.finish_job(job.id, final.value, now)
        return JobOutcome(False, final.value)


def _record(phase: Phase, step: _Done) -> PhaseRecord:
    return PhaseRecord(phase, _as_json(step.verdict), step.audit)


def _report_base(classification: ClassificationVerdict) -> dict[str, Any]:
    return {
        "primary": classification.primary.value,
        "priority": classification.priority.value,
        "fixed_in": classification.fixed_in,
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
    """Why the Verdict is unusable for ``phase``: wrong type, schema violations or fields
    its outcome needs left empty."""
    if not isinstance(verdict, _VERDICT_TYPES[phase]):
        return [f"{type(verdict).__name__} is not a {phase.value} Verdict"]
    data = _as_json(cast(Verdict, verdict))
    return validation_errors(schema_for(phase), data) or outcome_problems(phase, data)
