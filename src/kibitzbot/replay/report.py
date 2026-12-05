"""Replay scoring and ``replay report``.

Each sample is scored on its result for each version, ``latest_result``: the latest
finished job on the sample's commit for that version. A job run for an earlier selection
with another fix, or superseded before it ran, is listed, not scored:

- **Classification agreement**, pre-fix runs only, in label space: the predicted
  Classification maps through the profile's ``label_map`` to a label, which agrees when it
  is among the issue's actual labels that some Classification maps to. An issue with no
  such label is not counted and is listed instead. A post-fix run sees the fix, and the
  right answer there is ``duplicate`` with ``fixed_in``, so its Classification is listed but
  not scored for agreement.
- **Pre-fix duplicate misjudgments**: every sample has a fix, so any pre-fix ``duplicate``
  Classification is a misjudgment.
- **Post-fix "fixed" recognition**: ``fixed_in`` names the sample's fix pull request, its
  merge commit, or a commit only that pull request brings (``rev-list <merge>^1..<merge>``)
  by full id or a prefix the source clone resolves unambiguously.
- **Reproduction confirmed** (reference only): pre-fix Reproductions with outcome
  ``reproduced`` and a passed audit, of those that ran.

A phase that failed produces no score; the job and its error are listed. A sample is
evaluated on both versions once both of those jobs exist and neither failed.

``score_project`` scores the samples and jobs of the service's deployed profile: the stage
gate counts these only. ``score_candidate`` scores a candidate profile's
(``ReplaySample.candidate``) on their own, with the profile snapshot its jobs ran with;
they never stand in for the deployed profile's, whatever their issue and commit.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from kibitzbot.phases import AuditStatus, Phase
from kibitzbot.profile import ProjectProfile
from kibitzbot.replay.candidate import snapshot_profile
from kibitzbot.store import (
    Job,
    JobKind,
    JobStatus,
    ReplaySample,
    RunRow,
    Store,
    candidate_digests,
)
from kibitzbot.verdict import Primary, ReproductionOutcome

VARIANT = {JobKind.REPLAY_PRE_FIX: "pre-fix", JobKind.REPLAY_POST_FIX: "post-fix"}

TEMPLATE_NOTE = (
    "actual labels such as bug or enhancement may have been set by the issue template the "
    "reporter picked rather than by triage; they count all the same. Labels present at "
    "filing are marked [at filing]."
)


def actual_labels(sample: ReplaySample, profile: ProjectProfile) -> tuple[str, ...]:
    """The issue's labels that some Classification maps to (``needs-info`` excluded)."""
    mapped = {
        label.casefold() for key in Primary if (label := profile.label_for(key.value)) is not None
    }
    return tuple(label for label in sample.labels if label.casefold() in mapped)


def agrees(primary: Primary, actual: Sequence[str], profile: ProjectProfile) -> bool | None:
    """Whether the predicted label is among ``actual``; ``None`` when not counted (no mapped
    actual label)."""
    if not actual:
        return None
    predicted = profile.label_for(primary.value)
    return predicted is not None and predicted.casefold() in {a.casefold() for a in actual}


_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/(pull|commit)/(\w+)", re.IGNORECASE)
_REF = re.compile(r"(?<![\w/#])(?:([\w.-]+/[\w.-]+))?#(\d+)\b")
_PR_WORD = re.compile(r"\b(?:PR|pull request)\s*#?\s*(\d+)\b", re.IGNORECASE)
_HEX = re.compile(r"\b[0-9a-f]{7,64}\b", re.IGNORECASE)


def names_fix(
    fixed_in: str,
    repo: str,
    fix_pr: int,
    merge_commit: str,
    pr_commits: Sequence[tuple[str, int]],
) -> bool:
    """Whether ``fixed_in`` points at pull request ``fix_pr`` of ``repo``, or at a commit
    only that pull request brings (``pr_commits``, ``merge_commit`` among them): by full id,
    or by a prefix at least as long as the shortest that names the commit unambiguously
    (recorded with it in ``pr_commits``). A commit with no such length recorded (a sample
    selected before they were) counts by full id only."""
    text = fixed_in.strip()
    if not text:
        return False
    shortest = dict(pr_commits)
    if merge_commit:
        shortest.setdefault(merge_commit, len(merge_commit))

    def names_commit(prefix: str) -> bool:
        prefix = prefix.casefold()
        return any(
            len(prefix) >= length and commit.casefold().startswith(prefix)
            for commit, length in shortest.items()
        )

    def same_repo(name: str | None) -> bool:
        return name is None or name.casefold() == repo.casefold()

    for match in _URL.finditer(text):
        if not same_repo(match.group(1)):
            continue
        if match.group(2).casefold() == "pull" and match.group(3) == str(fix_pr):
            return True
        if match.group(2).casefold() == "commit" and names_commit(match.group(3)):
            return True
    without_urls = _URL.sub(" ", text)
    for match in _REF.finditer(without_urls):
        if same_repo(match.group(1)) and int(match.group(2)) == fix_pr:
            return True
    if any(int(m.group(1)) == fix_pr for m in _PR_WORD.finditer(without_urls)):
        return True
    if any(names_commit(m.group()) for m in _HEX.finditer(without_urls)):
        return True
    return text.lstrip("#").isdigit() and int(text.lstrip("#")) == fix_pr


@dataclass(frozen=True, slots=True)
class JobScore:
    job: Job
    runs: tuple[RunRow, ...]
    primary: Primary | None
    """``None`` when the Classification failed."""
    predicted_label: str | None
    agreement: bool | None
    fixed_in: str
    fixed_recognized: bool | None
    """Post-fix only."""
    duplicate_misjudged: bool | None
    """Pre-fix only."""
    reproduction: ReproductionOutcome | None
    reproduction_audit: AuditStatus | None
    confirmed: bool | None
    """Pre-fix Reproduction only."""
    error: str | None
    source: str | None
    clone_facts: dict | None


@dataclass
class ProjectScore:
    repo: str
    candidate: str = ""
    """Empty for the deployed profile, else the candidate's ``CandidateSnapshot.key``."""
    samples: list[ReplaySample] = field(default_factory=list)
    jobs: list[tuple[ReplaySample, JobScore]] = field(default_factory=list)

    def finished(self, kind: JobKind | None = None) -> list[JobScore]:
        return [s for _, s in self.jobs if kind is None or s.job.kind is kind]

    def evaluated(self) -> list[ReplaySample]:
        """Samples whose both versions have a result: their latest finished job on the
        sample's commit did not fail."""
        done: dict[int, set[JobKind]] = {}
        for sample, score in self.jobs:
            if score.error is None:
                done.setdefault(sample.number, set()).add(score.job.kind)
        return [s for s in self.samples if done.get(s.number, set()) >= set(VARIANT)]


def score_job(store: Store, sample: ReplaySample, job: Job, profile: ProjectProfile) -> JobScore:
    runs = tuple(store.runs_of(job.id))
    replay = store.replay_job(job.id)
    classification = _latest(runs, Phase.CLASSIFICATION)
    reproduction = _latest(runs, Phase.REPRODUCTION)
    primary = Primary(classification.verdict["primary"]) if _ok(classification) else None
    fixed_in = classification.verdict.get("fixed_in", "") if _ok(classification) else ""
    pre = job.kind is JobKind.REPLAY_PRE_FIX
    outcome = ReproductionOutcome(reproduction.verdict["outcome"]) if _ok(reproduction) else None
    error = job.result if is_failure(job) else None
    return JobScore(
        job=job,
        runs=runs,
        primary=primary,
        predicted_label=profile.label_for(primary.value) if primary else None,
        agreement=(
            agrees(primary, actual_labels(sample, profile), profile) if primary and pre else None
        ),
        fixed_in=fixed_in,
        fixed_recognized=(
            names_fix(
                fixed_in,
                sample.repo,
                sample.fix_pr or 0,
                sample.merge_commit or "",
                sample.pr_commits,
            )
            if primary and not pre
            else None
        ),
        duplicate_misjudged=(primary is Primary.DUPLICATE) if primary and pre else None,
        reproduction=outcome,
        reproduction_audit=reproduction.audit if _ok(reproduction) else None,
        confirmed=(
            outcome is ReproductionOutcome.REPRODUCED and reproduction.audit is AuditStatus.PASSED
            if outcome is not None and pre
            else None
        ),
        error=error,
        source=replay.source,
        clone_facts=replay.clone_facts,
    )


def latest_result(store: Store, sample: ReplaySample, kind: JobKind) -> Job | None:
    """The sample's result for ``kind``: the latest finished job of that kind on the
    sample's commit for it. A job superseded by another selection never ran there and is no
    result; a job that failed is, until a later job replaces it."""
    commit = sample.commit_for(kind)
    jobs = [
        j
        for j in store.replay_jobs(sample.repo, sample.number, sample.candidate)
        if j.kind is kind
        and j.status is JobStatus.DONE
        and not (j.result or "").startswith("superseded")
        and store.replay_job(j.id).commit == commit
    ]
    return jobs[-1] if jobs else None


def is_failure(job: Job) -> bool:
    return (job.result or "").startswith("failed")


def score_project(store: Store, repo: str, profile: ProjectProfile) -> ProjectScore:
    """The deployed profile's samples and results, scored with ``profile``."""
    return _score(store, ProjectScore(repo), lambda job: profile)


def score_candidate(store: Store, repo: str, candidate: str) -> ProjectScore:
    """The samples and results of the candidate profile ``candidate`` (a
    ``CandidateSnapshot.key``), scored with the profile snapshot its jobs ran with, which
    is the same for every job of the candidate."""
    parsed: list[ProjectProfile] = []

    def profile_of(job: Job) -> ProjectProfile:
        if not parsed:
            snapshot = store.replay_job(job.id).candidate
            if snapshot is None:
                raise ValueError(f"Replay job {job.id} has no candidate profile snapshot")
            parsed.append(snapshot_profile(snapshot))
        return parsed[0]

    return _score(store, ProjectScore(repo, candidate), profile_of)


def _score(
    store: Store, project: ProjectScore, profile_of: Callable[[Job], ProjectProfile]
) -> ProjectScore:
    for sample in store.replay_samples(project.repo, project.candidate):
        project.samples.append(sample)
        if sample.excluded is not None:
            continue
        for kind in VARIANT:
            job = latest_result(store, sample, kind)
            if job is not None:
                project.jobs.append((sample, score_job(store, sample, job, profile_of(job))))
    return project


def _latest(runs: Iterable[RunRow], phase: Phase) -> RunRow | None:
    matching = [r for r in runs if r.phase is phase]
    return matching[-1] if matching else None


def _ok(run: RunRow | None) -> bool:
    return run is not None and run.error_kind is None and run.verdict is not None


# Rendering ------------------------------------------------------------------------------


def _rate(hits: int, total: int) -> str:
    return f"{hits}/{total} ({hits / total:.1%})" if total else "0/0 (n/a)"


def _count(scores: Iterable[JobScore], attribute: str) -> tuple[int, int]:
    values = [getattr(s, attribute) for s in scores if getattr(s, attribute) is not None]
    return sum(1 for v in values if v), len(values)


def _title(project: ProjectScore) -> str:
    if not project.candidate:
        return f"Replay report: {project.repo} (deployed profile)"
    profile, image = candidate_digests(project.candidate)
    definition = f"Exec image definition sha256 {image[:12]}" if image else "Exec image used as is"
    return (
        f"Replay report: {project.repo} (candidate profile sha256 {profile[:12]}, {definition};"
        " not counted toward the stage gate)"
    )


def render(project: ProjectScore, store: Store) -> list[str]:
    owner = project.repo.split("/")[0].casefold()
    runnable = [s for s in project.samples if s.excluded is None]
    lines = [
        _title(project),
        f"  samples: {len(project.samples)} selected, {len(runnable)} runnable,"
        f" {len(project.samples) - len(runnable)} excluded;"
        f" {len(project.evaluated())} evaluated on both versions",
    ]
    pre = project.finished(JobKind.REPLAY_PRE_FIX)
    post = project.finished(JobKind.REPLAY_POST_FIX)
    lines.append(f"  Classification agreement (pre-fix only): {_rate(*_count(pre, 'agreement'))}")
    uncounted = sorted(
        {
            sample.number
            for sample, score in project.jobs
            if score.job.kind is JobKind.REPLAY_PRE_FIX
            and score.primary is not None
            and score.agreement is None
        }
    )
    if uncounted:
        lines.append(
            "    not counted (no label a Classification maps to): "
            + ", ".join(f"#{n}" for n in uncounted)
        )
    lines.append(
        "    note: post-fix runs see the fix; their Classification is listed below but not"
        " scored for agreement, only for fixed recognition."
    )
    lines.append(f"    note: {TEMPLATE_NOTE}")
    dup, dup_total = _count(pre, "duplicate_misjudged")
    lines.append(f"  pre-fix duplicate misjudgments: {dup} of {dup_total}")
    lines.append(f'  post-fix "fixed" recognition: {_rate(*_count(post, "fixed_recognized"))}')
    unavailable = sum(1 for s in pre if s.job.result == "platform_unavailable")
    lines.append(
        f"  reproduction confirmed (reference only): {_rate(*_count(pre, 'confirmed'))};"
        f" platform_unavailable: {unavailable}"
    )
    lines.append("Samples:")
    for sample in runnable:
        author = sample.author + (
            " (repository owner)" if sample.author.casefold() == owner else ""
        )
        filed = set(label.casefold() for label in sample.filed_labels)
        labels = (
            ", ".join(
                label + (" [at filing]" if label.casefold() in filed else "")
                for label in sample.labels
            )
            or "none"
        )
        lines.append(
            f"  #{sample.number} {sample.title!r} by {author}; fix PR #{sample.fix_pr}"
            f" (merge {sample.merge_commit}, pre-fix {sample.pre_fix_commit}); labels: {labels}"
        )
        jobs = store.replay_jobs(sample.repo, sample.number, sample.candidate)
        scored = {score.job.id: score for s, score in project.jobs if s.number == sample.number}
        for job in jobs:
            score = scored.get(job.id)
            if score is None:
                lines.append(
                    f"    {VARIANT[job.kind]:<8} job {job.id}: {job.status.value}"
                    + (f" - {job.result}" if job.result else "")
                    + (" (superseded)" if job.status is JobStatus.DONE else "")
                )
                continue
            lines.extend(_job_lines(score))
    excluded = [s for s in project.samples if s.excluded is not None]
    if excluded:
        lines.append("Excluded (not run):")
        lines.extend(f"  #{s.number}: {s.excluded}" for s in excluded)
    return lines


def _job_lines(score: JobScore) -> list[str]:
    job = score.job
    head = f"    {VARIANT[job.kind]:<8} job {job.id}: {job.result}"
    lines = [head]
    if score.primary is not None:
        if score.job.kind is JobKind.REPLAY_POST_FIX:
            agreement = "not scored for agreement (post-fix)"
        else:
            agreement = {True: "agrees", False: "disagrees", None: "not counted"}[score.agreement]
        text = (
            f"      Classification {score.primary.value} -> label {score.predicted_label or '-'}:"
            f" {agreement}"
        )
        if score.duplicate_misjudged:
            text += "; duplicate misjudgment"
        if score.fixed_recognized is not None:
            recognized = "recognized" if score.fixed_recognized else "not recognized"
            text += f"; fixed_in {score.fixed_in!r}: {recognized}"
        lines.append(text)
    if score.reproduction is not None:
        audit = score.reproduction_audit.value if score.reproduction_audit else "-"
        confirmed = "confirmed" if score.confirmed else "not confirmed"
        lines.append(f"      Reproduction {score.reproduction.value}, audit {audit}: {confirmed}")
    if score.source is not None and score.clone_facts:
        facts = score.clone_facts
        lines.append(
            f"      source: restricted clone {score.source} at {facts['commit']}"
            f" ({facts['commits']} commits, refs {', '.join(facts['refs'])}, no remote)"
        )
    for run in score.runs:
        record = Path(run.exec_log_ref).parent.name if run.exec_log_ref else "-"
        status = run.error_kind.value if run.error_kind else "ok"
        audit = f", audit {run.audit.value}" if run.audit else ""
        lines.append(f"      run {run.id} {run.phase.value}: {status}{audit}; record {record}")
    return lines
