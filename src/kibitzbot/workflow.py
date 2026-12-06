"""Issue workflow: drives one triage or Follow-up job through its phases and the issue
state machine.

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

An issue kibitzbot must not close (marked never-close, or closed by kibitzbot before and so
reopened since, see ``WritePublisher.refuses_close``) is never closed again: a duplicate
Verdict on it ends ``reported`` and its close is refused. The duplicate comment tells the
Reporter that a reply reopens the issue only when the run closes it.

Reopen (a job of kind ``reopen``, queued when the Reporter comments on an issue kibitzbot
closed as a duplicate) runs no phase: it hands one ``reopen`` write to ``WritePublisher``,
which in Shadow mode only drafts it, and the issue stays as it was. Once the issue is open
again (the reopen was executed, or someone reopened the issue before the job ran) it is
handled like a Maintainer's reopen of an issue kibitzbot closed: marked never-close, its
conversation and unfinished triage jobs dropped, one triage from scratch queued. GitHub's
``reopened`` webhook for kibitzbot's own reopen is ignored as a bot event, so the job does
this itself. A triage of an issue marked never-close gives Classification what kibitzbot
took the issue for and the thread's comments by people along with the body; when kibitzbot
carried out the reopen, the Reporter's reply that queued it comes first (a first triage
reads the body only).

A job's first run (triage or Follow-up) fetches the default branch into the repository's
clone in the clone pool and pins the job to the fetched commit. A job resumed after a
re-queue or a restart keeps that commit without fetching, so all of its phases look at the
same code; if the commit is no longer in the clone the job fails like a failed fetch. A
job with finished phases but no pinned commit (begun by a release that did not pin) starts
over in a new conversation, so no Verdict is paired with one from another commit.

Follow-up (a job of kind ``follow_up``, released from a merge window on a ``reported`` or
``needs-info`` issue) continues the issue's conversation with the batch's changes and
applies the Follow-up Verdict (rules in ``kibitzbot.followup``):

    verified Maintainer stop -> stopped        (relabel to wontfix / invalid, one
                                                 confirmation quoting the Maintainer)
    otherwise: Classification change (relabel), then a new Reproduction (-> reported or
    needs-info), then the reply; without a Reproduction the state stays as it was.

A failed Follow-up phase, or a failed clone pool fetch before it, leaves the issue in the
state it had (with ``last_error``) instead of ``failed``: its triage result stays valid and
later comments still trigger Follow-ups. An issue whose conversation no longer exists
(session files past retention) is triaged again from scratch instead.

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
from pathlib import Path
from typing import Any, Protocol, cast

from kibitzbot.clone_pool import CloneError, ClonePool
from kibitzbot.context import RunContext
from kibitzbot.drafts import PhaseRecord, WriteKind, WriteOp
from kibitzbot.followup import (
    STOP_PRIMARY,
    batch_changes,
    follow_up_language,
    human_comments,
    relabel,
    verify_stop,
)
from kibitzbot.github import GitHubApp
from kibitzbot.harness.agy import QuotaReading
from kibitzbot.issue import Issue, Reopened
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import NEEDS_INFO, ProjectProfile
from kibitzbot.quota import exhausted
from kibitzbot.render import CommentStyle, render_comment, reply_language
from kibitzbot.runner import PhaseRunner, SessionRef
from kibitzbot.runtime.worktree import WorktreeError, run_git
from kibitzbot.store import Job, JobKind, Lane, RunRow, Store
from kibitzbot.trigger import TRIAGED_STATES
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
        bot_login: str,
    ) -> None:
        self._store = store
        self._github = github
        self._runner = runner
        self._writes = writes
        self._clones = clones
        self._clock = clock
        self._explanation_limit = explanation_limit
        self._watch = failure_watch
        self._bot_login = bot_login

    def run(self, job: Job, profile: ProjectProfile) -> JobOutcome:
        if job.kind is JobKind.REOPEN:
            return self._reopen(job, profile)
        if job.pinned_commit is None and self._store.completed_runs(job.id):
            # Begun by a release that did not pin commits: which commit its finished phases
            # saw is unknown, so the job starts over, its phases and conversation set aside
            # (a Follow-up then finds no conversation and turns into a new triage).
            with self._store.transaction():
                self._store.discard_runs(job.id, self._clock())
                self._store.reset_session(job.repo, job.number)
        if job.kind is JobKind.FOLLOW_UP:
            return self._follow_up(job, profile)
        return self._triage(job, profile)

    def _triage(self, job: Job, profile: ProjectProfile) -> JobOutcome:
        snapshot = self._github.issue(job.repo, job.number)
        if not snapshot.open or snapshot.is_pull_request:
            with self._store.transaction():
                self._store.set_state(job.repo, job.number, IssueState.SKIPPED, self._clock())
                self._store.finish_job(job.id, "issue closed before triage", self._clock())
            return JobOutcome(False, "issue closed before triage")
        # A first triage reads the body only. An issue kibitzbot closed and that is open
        # again (never-close) is triaged from scratch with the thread's human comments too,
        # the reply that queued the reopen first among them, and what it was taken for.
        record = self._store.get_issue(job.repo, job.number)
        if record is not None and record.no_close:
            issue = dataclasses.replace(
                snapshot.issue,
                comments=human_comments(snapshot.issue),
                reopened=Reopened(record.closed_as_duplicate_of, record.reopen_comment),
            )
        else:
            issue = dataclasses.replace(snapshot.issue, comments=())
        try:
            ctx = self._context(job)
        except CloneError as exc:
            return self._fail(job, f"clone pool: {exc}")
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

        if final is IssueState.CLOSED_DUPLICATE and self._writes.refuses_close(
            job.repo, job.number
        ):
            final = IssueState.REPORTED
        # Whether the duplicate note promises a reopen on reply: only when the run closes it.
        comment["closes"] = final is IssueState.CLOSED_DUPLICATE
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
        return self._publish(
            job, profile, issue, final, records, writes, primary=classification.primary.value
        )

    def _follow_up(self, job: Job, profile: ProjectProfile) -> JobOutcome:
        record = self._store.get_issue(job.repo, job.number)
        if record is None or record.state not in TRIAGED_STATES:
            state = record.state.value if record else "unknown"
            return self._finish(job, f"no Follow-up: issue is {state}")
        snapshot = self._github.issue(job.repo, job.number)
        if not snapshot.open or snapshot.is_pull_request:
            return self._finish(job, "issue closed before the Follow-up")
        if record.conversation_id is None:
            now = self._clock()
            with self._store.transaction():
                self._store.set_state(job.repo, job.number, IssueState.QUEUED, now)
                self._store.enqueue(
                    Lane.LIVE, JobKind.TRIAGE, job.repo, job.number, f"follow-up {job.id}", now
                )
                self._store.finish_job(job.id, "no conversation to continue: triage again", now)
            return JobOutcome(False, "no conversation to continue: triage again")
        prior = record.state
        changes = batch_changes(self._store.follow_up_batch(job.id))
        issue = dataclasses.replace(snapshot.issue, changes=changes)
        try:
            ctx = self._context(job)
        except CloneError as exc:
            return self._fail(job, f"clone pool: {exc}", prior)
        done = self._store.completed_runs(job.id)
        step = self._phase(job, ctx, issue, Phase.FOLLOW_UP, profile, done, keep_state=prior)
        if isinstance(step, _Stopped):
            return step.outcome
        verdict = cast(FollowUpVerdict, step.verdict)
        records = [_record(Phase.FOLLOW_UP, step)]
        style = CommentStyle(
            language=reply_language(profile.reply_language, follow_up_language(snapshot.issue)),
            reporter=issue.author,
            repo=job.repo,
            explanation_limit=self._explanation_limit,
        )
        check = verify_stop(verdict, changes)
        if check.rejected is not None:
            log.warning("job %s: stop signal not accepted: %s", job.id, check.rejected)
            self._store.note_run(job.id, Phase.FOLLOW_UP, f"stop not accepted: {check.rejected}")

        if check.stop is not None:
            primary = STOP_PRIMARY[check.stop]
            report: dict[str, Any] = {
                "kind": "stopped",
                "primary": primary.value,
                "stop": check.stop.value,
                "stop_quote": verdict.stop_quote.strip(),
            }
            writes = relabel(profile, record.classification, primary)
            writes.append(_comment(report, style))
            return self._publish(
                job,
                profile,
                issue,
                IssueState.STOPPED,
                records,
                writes,
                primary=primary.value,
                context=verdict.recorded_context,
                keep_state=prior,
            )

        final = prior
        primary_value = record.classification
        report = {"kind": "follow_up", "explanation": verdict.explanation}
        writes = []
        added: list[str] = []
        change = verdict.classification_change
        if change is not None:
            primary_value = change.primary.value
            for op in relabel(profile, record.classification, change.primary):
                if op.kind is WriteKind.LABELS:
                    added += op.payload["labels"]
                else:
                    writes.append(op)
            report.update(
                primary=change.primary.value,
                priority=change.priority.value,
                duplicate_of=change.duplicate_of,
                fixed_in=change.fixed_in,
            )
        reproduced = False
        if verdict.rerun_reproduction and not profile.has_executable_platform:
            self._store.note_run(
                job.id, Phase.FOLLOW_UP, "rerun_reproduction ignored: no executable platform"
            )
        elif verdict.rerun_reproduction:
            step = self._phase(job, ctx, issue, Phase.REPRODUCTION, profile, done, keep_state=prior)
            if isinstance(step, _Stopped):
                return step.outcome
            records.append(_record(Phase.REPRODUCTION, step))
            final, report = _reproduction_report(
                report, cast(ReproductionVerdict, step.verdict), step.audit
            )
            needs_info = profile.label_for(NEEDS_INFO)
            if final is IssueState.NEEDS_INFO and prior is not IssueState.NEEDS_INFO and needs_info:
                added.append(needs_info)
            reproduced = True
        if added:
            writes.append(WriteOp(WriteKind.LABELS, {"labels": added}))
        if verdict.reply_needed or reproduced:
            writes.append(_comment(report, style))
        return self._publish(
            job,
            profile,
            issue,
            final,
            records,
            writes,
            primary=primary_value,
            context=verdict.recorded_context,
            keep_state=prior,
        )

    def _reopen(self, job: Job, profile: ProjectProfile) -> JobOutcome:
        record = self._store.get_issue(job.repo, job.number)
        if record is None or record.no_close:
            return self._finish(job, "no reopen: the issue is marked never-close")
        snapshot = self._github.issue(job.repo, job.number)
        if not snapshot.open:
            # kibitzbot may count a close as its own whose outcome it never learned; GitHub
            # knows whether the close in effect is the App's or a person's.
            closer = snapshot.closed_by or "unknown"
            if closer.casefold() != self._bot_login.casefold():
                return self._finish(job, f"no reopen: closed by {closer}")
            result = self._writes.publish(
                job,
                profile,
                snapshot.issue.title,
                f"reopen (job {job.id})",
                IssueState.QUEUED.value,
                (),
                [WriteOp(WriteKind.REOPEN, {})],
            )
            if result.blocked is not None:
                return self._finish(job, f"failed: {result.blocked}")
            if WriteKind.REOPEN.value not in self._store.executed_ops(job.repo, job.number, job.id):
                return self._finish(job, "reopen drafted")
        now = self._clock()
        # The Reporter's comment is pinned only when kibitzbot reopened the issue, as GitHub's
        # timeline names the App as the last to reopen it: a recorded or lost answer to this
        # job's reopen does not tell, since an issue someone else reopened first takes the
        # request without a change. Their reopen is handled like a Maintainer's. The job's
        # source is the delivery of that comment.
        reopened_here = (self._github.last_reopener(job.repo, job.number) or "").casefold() == (
            self._bot_login.casefold()
        )
        comment = self._store.event_comment(job.source) if reopened_here else 0
        with self._store.transaction():
            self._store.mark_reopened(job.repo, job.number, now, comment=comment)
            self._store.set_closed(job.repo, job.number, None)
            self._store.set_state(job.repo, job.number, IssueState.QUEUED, now)
            self._store.enqueue(
                Lane.LIVE, JobKind.TRIAGE, job.repo, job.number, f"reopen {job.id}", now
            )
            self._store.finish_job(job.id, "reopened: triage again", now)
        return JobOutcome(False, "reopened: triage again")

    def _finish(self, job: Job, result: str) -> JobOutcome:
        self._store.finish_job(job.id, result, self._clock())
        return JobOutcome(False, result)

    def _context(self, job: Job) -> RunContext:
        """The job's run context: the commit and clone its first run was pinned to, or, for
        a job without one yet, the default branch fetched now (and pinned)."""
        if job.pinned_commit is None or job.pinned_source is None:
            source, commit = self._clones.sync(job.repo, self._github.default_branch(job.repo))
            self._store.pin_job(job.id, source, commit)
            return RunContext.live(job.repo, commit, source)
        source, commit = Path(job.pinned_source), job.pinned_commit
        try:
            run_git(source, ("cat-file", "-e", f"{commit}^{{commit}}"))
        except WorktreeError:
            raise CloneError(
                f"{job.repo}: pinned commit {commit} is no longer in the clone pool"
            ) from None
        return RunContext.live(job.repo, commit, source)

    def _phase(
        self,
        job: Job,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        done: dict[Phase, RunRow],
        *,
        keep_state: IssueState | None = None,
    ) -> _Done | _Stopped:
        """Run ``phase`` unless the job already has its Verdict. A triage marks the issue
        ``classifying``/``reproducing`` meanwhile; a Follow-up passes ``keep_state``, the
        issue's state, which it keeps through the run and after a failure."""
        if phase in done:
            row = done[phase]
            return _Done(parse_verdict(phase, row.verdict), row.audit)
        if keep_state is None:
            state = (
                IssueState.CLASSIFYING if phase is Phase.CLASSIFICATION else IssueState.REPRODUCING
            )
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
            return _Stopped(self._settle(job, phase, error_kind, disposition, cause, keep_state))
        return _Done(cast(Verdict, verdict), outcome.audit)

    def _settle(
        self,
        job: Job,
        phase: Phase,
        error_kind: ErrorKind,
        disposition: Disposition,
        cause: str | None,
        keep_state: IssueState | None,
    ) -> JobOutcome:
        reason = f"{phase.value}: {error_kind.value}"
        if cause is not None:
            reason += f" ({cause})"
        if disposition is Disposition.REQUEUE:
            with self._store.transaction():
                self._store.set_state(
                    job.repo,
                    job.number,
                    keep_state or IssueState.QUEUED,
                    self._clock(),
                    last_error=reason,
                )
                self._store.requeue_job(job.id, reason)
            return JobOutcome(True, reason)
        return self._fail(job, reason, keep_state)

    def _fail(self, job: Job, reason: str, keep_state: IssueState | None = None) -> JobOutcome:
        with self._store.transaction():
            self._store.set_state(
                job.repo,
                job.number,
                keep_state or IssueState.FAILED,
                self._clock(),
                last_error=reason,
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
        *,
        primary: str | None,
        context: tuple[str, ...] = (),
        keep_state: IssueState | None = None,
    ) -> JobOutcome:
        kind = "follow-up" if job.kind is JobKind.FOLLOW_UP else "triage"
        result = self._writes.publish(
            job,
            profile,
            issue.title,
            f"{kind} run (job {job.id})",
            final.value,
            records,
            writes,
        )
        if result.blocked is not None:
            return self._fail(job, result.blocked, keep_state)
        now = self._clock()
        with self._store.transaction():
            self._store.set_state(job.repo, job.number, final, now)
            if primary is not None:
                self._store.set_classification(job.repo, job.number, primary)
            if context:
                self._store.add_recorded_context(job.repo, job.number, list(context))
            self._store.finish_job(job.id, final.value, now)
        return JobOutcome(False, final.value)


def _comment(report: dict[str, Any], style: CommentStyle) -> WriteOp:
    return WriteOp(
        WriteKind.COMMENT, {"kind": report["kind"], "body": render_comment(report, style)}
    )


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
