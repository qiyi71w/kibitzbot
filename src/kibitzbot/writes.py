"""The single path from planned writes to GitHub: stage gate, secret scan, execution, Drafts.

``WritePublisher.publish`` takes the ``WriteOp`` values one run planned and:

1. resolves label names against the labels the repository has now, dropping any it does
   not have, so no label is ever created; keeps in a removal only labels kibitzbot itself
   added according to its write record (see ``_own_labels``), so a label someone else
   added is never removed;
2. sorts each operation: already executed for this run (skipped), refused (closing an
   issue marked never-close), executed (needs a stage at or below the project's effective
   write stage) or drafted (needs a higher stage);
3. renders the Draft for drafted operations and scans every outgoing text for secrets:
   comments, the Draft, and the run's Verdicts (the Draft contains them; without a Draft
   they are scanned on their own, so the result does not depend on the stage). A finding
   blocks all of the run's writes, Draft included: the caller marks the run ``failed`` and
   an alert naming only the pattern and place is raised;
4. executes the operations, recording each as it completes, then posts the Draft.

The effective stage is ``min(profile stage, runtime override)`` read from the store on each
publish, so a changed override applies from the next write without a restart.

``acknowledge`` adds the 👀 reaction when an event starts a run, through the same stage
gate. Below the ``labels`` stage it does nothing and the run's Draft shows the reaction.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

import httpx

from kibitzbot.alerts import Alert, Alerter, AlertKind
from kibitzbot.drafts import (
    DraftPublisher,
    PhaseRecord,
    WriteKind,
    WriteOp,
    draft_title,
    render_draft,
)
from kibitzbot.github import GitHubApp, GitHubError
from kibitzbot.profile import ProjectProfile, WriteStage, effective_stage
from kibitzbot.secret_scan import describe, scan_texts
from kibitzbot.store import Job, Store, WriteDisposition

log = logging.getLogger(__name__)

EYES = "eyes"
NO_CLOSE_REASON = "the issue was reopened after kibitzbot closed it and is never closed again"


@dataclass(frozen=True, slots=True)
class PublishResult:
    blocked: str | None = None
    """Why nothing was written (a secret-scan finding); ``None`` when the writes went out."""


class WritePublisher:
    def __init__(
        self,
        store: Store,
        github: GitHubApp,
        drafts: DraftPublisher,
        alerter: Alerter,
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._github = github
        self._drafts = drafts
        self._alerter = alerter
        self._clock = clock

    def stage_for(self, profile: ProjectProfile) -> WriteStage:
        return effective_stage(profile.write_stage, self._store.stage_override(profile.repo))

    def acknowledge(self, job_id: int, profile: ProjectProfile, number: int) -> None:
        """Add 👀 to an issue whose event just queued a run, if the stage allows it.

        Best effort: when GitHub fails the run's own writes add the reaction instead.
        """
        stage = self.stage_for(profile)
        if WriteKind.REACTION.required_stage.rank > stage.rank:
            return
        if WriteKind.REACTION.value in self._store.executed_ops(profile.repo, number, job_id):
            return
        try:
            self._github.add_reaction(profile.repo, number, EYES)
        except (GitHubError, httpx.HTTPError) as exc:
            log.warning("👀 on %s#%s deferred to the run: %s", profile.repo, number, exc)
            return
        self._store.record_write(
            job_id,
            profile.repo,
            number,
            WriteKind.REACTION.value,
            {"content": EYES},
            WriteDisposition.EXECUTED,
            self._clock(),
        )

    def publish(
        self,
        job: Job,
        profile: ProjectProfile,
        issue_title: str,
        run_label: str,
        outcome: str,
        records: Sequence[PhaseRecord],
        writes: Sequence[WriteOp],
    ) -> PublishResult:
        stage = self.stage_for(profile)
        record = self._store.get_issue(job.repo, job.number)
        no_close = record is not None and record.no_close
        done = self._store.executed_ops(job.repo, job.number, job.id)
        execute: list[WriteOp] = []
        drafted: list[WriteOp] = []
        refused: list[tuple[WriteOp, str]] = []
        for op in writes:
            if op.kind is WriteKind.LABELS:
                op = self._existing_labels(profile.repo, op)
                if not op.payload["labels"]:
                    continue
            if op.kind is WriteKind.UNLABEL:
                op = self._own_labels(job, op, stage)
                if not op.payload["labels"]:
                    continue
            if op.kind.value in done:
                continue
            if op.kind is WriteKind.CLOSE and no_close:
                refused.append((op, NO_CLOSE_REASON))
            elif op.kind.required_stage.rank <= stage.rank:
                execute.append(op)
            else:
                drafted.append(op)

        draft = None
        if drafted:
            draft = render_draft(
                job.repo,
                job.number,
                issue_title,
                run_label,
                outcome,
                records,
                drafted,
                stage=stage,
                executed=execute,
                refused=refused,
            )
        texts = [("comment", op.payload["body"]) for op in execute if op.kind is WriteKind.COMMENT]
        if draft is not None:
            texts += [("Draft", f"{draft_title(job.repo, job.number)}\n{draft}")]
        else:
            # The Verdicts every outgoing text derives from, scanned even when no Draft
            # shows them, so the outcome does not depend on the write stage. Sanitizing
            # may have dropped a secret (e.g. a push URL) from the comment itself.
            texts += [
                (f"{r.phase.value} Verdict", json.dumps(r.verdict, ensure_ascii=False))
                for r in records
            ]
        findings = scan_texts(texts)
        if findings:
            reason = f"secret scan blocked every write: {describe(findings)}"
            self._alerter.alert(
                Alert(AlertKind.WRITES_BLOCKED, f"{job.repo}#{job.number}: {reason}")
            )
            return PublishResult(blocked=reason)

        for op in execute:
            self._execute(job.repo, job.number, op)
            self._store.record_write(
                job.id,
                job.repo,
                job.number,
                op.kind.value,
                op.payload,
                WriteDisposition.EXECUTED,
                self._clock(),
            )
        shown = [(op.kind.value, op.payload, WriteDisposition.DRAFTED) for op in drafted]
        shown += [(op.kind.value, op.payload, WriteDisposition.REFUSED) for op, _ in refused]
        if draft is not None:
            existing = self._store.draft_for(job.repo, job.number)
            shadow, comment_id = self._drafts.post(existing, job.repo, job.number, draft)
            self._store.record_draft_post(job, shadow, comment_id, shown, self._clock())
        else:
            for op_name, payload, disposition in shown:
                self._store.record_write(
                    job.id, job.repo, job.number, op_name, payload, disposition, self._clock()
                )
        return PublishResult()

    def _existing_labels(self, repo: str, op: WriteOp) -> WriteOp:
        """The labels of ``op`` that the repository has, under the repository's spelling."""
        existing = {name.casefold(): name for name in self._github.labels(repo)}
        kept = [
            existing[name.casefold()]
            for name in op.payload["labels"]
            if name.casefold() in existing
        ]
        dropped = [name for name in op.payload["labels"] if name.casefold() not in existing]
        if dropped:
            log.warning("%s: labels missing from the repository, not written: %s", repo, dropped)
        return WriteOp(WriteKind.LABELS, {"labels": kept})

    def _own_labels(self, job: Job, op: WriteOp, stage: WriteStage) -> WriteOp:
        """The labels of a removal that kibitzbot added to the issue and has not removed.

        A label counts when the write record shows kibitzbot executed its addition. One it
        only drafted counts only while the removal is drafted too, so the Draft shows the
        whole change; executing that removal could take away a label someone else added.
        """
        executed: set[str] = set()
        drafted: set[str] = set()
        for name, payload, disposition in self._store.writes_for(job.repo, job.number):
            labels = {label.casefold() for label in payload.get("labels", ())}
            if name == WriteKind.LABELS.value:
                if disposition == WriteDisposition.EXECUTED.value:
                    executed |= labels
                elif disposition == WriteDisposition.DRAFTED.value:
                    drafted |= labels
            elif name == WriteKind.UNLABEL.value:
                if disposition == WriteDisposition.EXECUTED.value:
                    executed -= labels
                drafted -= labels
        allowed = executed
        if WriteKind.UNLABEL.required_stage.rank > stage.rank:
            allowed = executed | drafted
        kept = [label for label in op.payload["labels"] if label.casefold() in allowed]
        return WriteOp(WriteKind.UNLABEL, {"labels": kept})

    def _execute(self, repo: str, number: int, op: WriteOp) -> None:
        if op.kind is WriteKind.REACTION:
            self._github.add_reaction(repo, number, op.payload["content"])
        elif op.kind is WriteKind.LABELS:
            self._github.add_labels(repo, number, op.payload["labels"])
        elif op.kind is WriteKind.UNLABEL:
            for label in op.payload["labels"]:
                self._github.remove_label(repo, number, label)
        elif op.kind is WriteKind.COMMENT:
            self._github.create_comment(repo, number, op.payload["body"])
        else:
            self._github.close_issue(repo, number, op.payload["state_reason"])
