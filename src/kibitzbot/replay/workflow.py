"""Replay jobs: one version of one sample, run end to end on its restricted clone.

A job of kind ``replay_pre_fix`` runs at the first parent of the fix's merge commit:
Classification, then Reproduction (with both audit steps, done by the Phase runner in a
Replay run) when the Verdict needs one and the profile has an executable platform. When it
needs one but no platform can run it, the result is ``platform_unavailable`` provided the
Classification's static evidence audit passed, as in live triage; otherwise the job fails.
A job of kind ``replay_post_fix`` runs at the merge commit: Classification only, whose
duplicate and ``fixed_in`` fields carry the duplicate / already-fixed recognition.

Each job starts by building its restricted clone (``kibitzbot.replay.clone``) and passes it
as ``RunContext.source``, with ``as_of`` the issue's creation time. A Replay job never
touches the issue's live state or conversation and makes no GitHub write and no Draft: the
workflow has no GitHub client at all. Phase failures are settled as in live triage
(``kibitzbot.workflow.failure_disposition``): back to the queue for an account problem,
otherwise the job ends failed. Phase records go to the shared run table under the job.

A candidate profile's job (``kibitzbot.replay.candidate``) runs on the candidate's own
sample, with the profile snapshot the caller passes, and its Exec containers come from the
candidate's image definition (``RunContext.exec_images``). Before each phase the definition
is checked again; one removed, changed or no longer trusted since the job was queued ends
the job failed, with that reason.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from kibitzbot.context import ExecImages, RunContext
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import ProjectProfile
from kibitzbot.replay.candidate import definition_problem
from kibitzbot.replay.clone import (
    ReplayCloneError,
    SourceClones,
    build_restricted_clone,
    remove_clone,
)
from kibitzbot.runner import PhaseRunner, SessionRef
from kibitzbot.store import Job, JobKind, RunRow, Store
from kibitzbot.verdict import (
    ClassificationVerdict,
    ReproductionVerdict,
    Verdict,
    outcome_problems,
    parse_verdict,
    schema_for,
    validation_errors,
)
from kibitzbot.workflow import (
    Disposition,
    FailureWatch,
    JobOutcome,
    account_cause,
    failure_disposition,
)

_VERDICT_TYPES: dict[Phase, type] = {
    Phase.CLASSIFICATION: ClassificationVerdict,
    Phase.REPRODUCTION: ReproductionVerdict,
}


class ReplayWorkflow:
    def __init__(
        self,
        store: Store,
        runner: PhaseRunner,
        sources: SourceClones,
        work_dir: Path,
        clock: Callable[[], datetime],
        failure_watch: FailureWatch,
    ) -> None:
        self._store = store
        self._runner = runner
        self._sources = sources
        self._work_dir = work_dir
        self._clock = clock
        self._watch = failure_watch

    def run(self, job: Job, profile: ProjectProfile) -> JobOutcome:
        """Run the job with ``profile``: the service's, or a candidate job's snapshot."""
        row = self._store.replay_job(job.id)
        sample = self._store.replay_sample(job.repo, job.number, row.candidate_key)
        if sample is None or sample.excluded is not None:
            return self._finish(job, "failed: the sample is not runnable")
        commit = sample.commit_for(job.kind)
        if row.commit != commit:
            # Queued for an earlier selection of the sample, with another fix.
            return self._finish(job, f"superseded: selected again at {commit}")
        exec_images = None
        if row.candidate is not None:
            exec_images = ExecImages(Path(row.candidate.directory), row.candidate.image_digest)
        clone = self._work_dir / f"job-{job.id}"
        remove_clone(clone)  # left over from an interrupted run
        try:
            source, _ = self._sources(job.repo)
            facts = build_restricted_clone(source, row.commit, clone)
        except ReplayCloneError as exc:
            return self._finish(job, f"failed: {exc}")
        try:
            self._store.set_replay_source(job.id, str(clone), facts)
            ctx = RunContext.replay(
                job.repo, facts["commit"], sample.created_at, clone, exec_images
            )
            issue = Issue(
                sample.number, sample.title, sample.body or "", sample.author, sample.created_at
            )
            return self._phases(job, ctx, issue, profile)
        finally:
            remove_clone(clone)

    def _phases(
        self, job: Job, ctx: RunContext, issue: Issue, profile: ProjectProfile
    ) -> JobOutcome:
        done = self._store.completed_runs(job.id)
        step = self._phase(job, ctx, issue, Phase.CLASSIFICATION, profile, done)
        if isinstance(step, JobOutcome):
            return step
        classification = cast(ClassificationVerdict, step[0])
        if job.kind is JobKind.REPLAY_POST_FIX or not classification.needs_reproduction:
            return self._finish(job, f"classified: {classification.primary.value}")
        if not profile.has_executable_platform:
            if step[1] is not AuditStatus.PASSED:
                return self._finish(
                    job, "failed: classification: static evidence audit did not pass"
                )
            return self._finish(job, "platform_unavailable")
        step = self._phase(job, ctx, issue, Phase.REPRODUCTION, profile, done)
        if isinstance(step, JobOutcome):
            return step
        reproduction = cast(ReproductionVerdict, step[0])
        audit = step[1].value if step[1] is not None else "none"
        return self._finish(job, f"reproduction: {reproduction.outcome.value} (audit {audit})")

    def _phase(
        self,
        job: Job,
        ctx: RunContext,
        issue: Issue,
        phase: Phase,
        profile: ProjectProfile,
        done: dict[Phase, RunRow],
    ) -> tuple[Verdict, AuditStatus | None] | JobOutcome:
        if phase in done:
            row = done[phase]
            return parse_verdict(phase, row.verdict), row.audit
        replay = self._store.replay_job(job.id)
        if replay.candidate is not None:
            problem = definition_problem(replay.candidate, profile)
            if problem is not None:
                return self._finish(job, f"failed: {phase.value}: {problem}")
        session = SessionRef(replay.conversation_id, replay.cumulative)
        run_id = self._store.start_run(
            job, phase, profile.model_for(phase), session.conversation_id, self._clock()
        )
        outcome = self._runner.run(ctx, issue, phase, profile, session)
        result = outcome.result
        if result is not None and result.conversation_id:
            self._store.save_replay_session(
                job.id, result.conversation_id, result.cumulative or session.cumulative
            )
        verdict = result.verdict if result is not None else None
        error_kind = outcome.error_kind
        note = None
        verdict_data = None
        if error_kind is None:
            problems = _unusable(phase, verdict)
            if problems:
                error_kind = ErrorKind.SCHEMA_INVALID
                note = "; ".join(problems)
            else:
                verdict_data = _as_json(cast(Verdict, verdict))
        disposition = Disposition.FAIL
        cause = None
        if error_kind is not None:
            where = f"replay {job.repo}#{job.number} {job.kind.value} {phase.value}"
            recheck = self._watch.phase_failed(error_kind, where)
            disposition = failure_disposition(error_kind, recheck)
            if error_kind not in (ErrorKind.AUTH_FAILED, ErrorKind.QUOTA_EXHAUSTED):
                cause = account_cause(recheck)
            if cause is not None:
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
        if error_kind is None:
            return cast(Verdict, verdict), outcome.audit
        reason = f"{phase.value}: {error_kind.value}" + (f" ({cause})" if cause else "")
        if disposition is Disposition.REQUEUE:
            self._store.requeue_job(job.id, reason)
            return JobOutcome(True, reason)
        if replay.candidate is not None and error_kind is ErrorKind.RUNTIME_ERROR:
            # The run environment refuses a candidate definition changed during the phase.
            problem = definition_problem(replay.candidate, profile)
            if problem is not None:
                reason = f"{phase.value}: {problem}"
        return self._finish(job, f"failed: {reason}")

    def _finish(self, job: Job, result: str) -> JobOutcome:
        self._store.finish_job(job.id, result, self._clock())
        return JobOutcome(False, result)


def _unusable(phase: Phase, verdict: Verdict | None) -> list[str]:
    """Why the Verdict cannot be scored: wrong type, schema violations or missing fields."""
    expected = _VERDICT_TYPES[phase]
    if not isinstance(verdict, expected):
        return [f"expected a {expected.__name__}, got {type(verdict).__name__}"]
    data = _as_json(verdict)
    return validation_errors(schema_for(phase), data) or outcome_problems(phase, data)


def _as_json(verdict: Verdict) -> dict[str, Any]:
    return json.loads(json.dumps(dataclasses.asdict(verdict)))
