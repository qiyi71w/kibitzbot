"""Replay sample selection: a closed issue, the merged pull request that fixed it, and the
two versions it is replayed on.

Everything comes from the issue index and the repository's clone in the clone pool, synced
with its default branch:

- the fix is a merged pull request of the same repository linked to the issue: first one
  that closed it (timeline ``closed`` event with that pull request as its source), else one
  whose merge commit is the commit that closed the issue (``closed`` event ``commit_id``),
  else one linked in the Development sidebar. A cross-reference alone is not a fix. Two or
  more at the deciding level make the sample ambiguous;
- post-fix = the pull request's merge commit, pre-fix = that commit's first parent; a merge
  commit outside the default branch's history excludes the sample, and so does one with the
  same content as its first parent: the two versions do not differ (for example, the fix
  reached the default branch through another pull request first); the commits only the
  pull request brings (``rev-list <merge>^1..<merge>``) are recorded for scoring
  ``fixed_in``;
- the issue's title and body are rebuilt as filed (cut off at its creation time); when the
  index withholds the body, the sample is excluded and listed, never run.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import cast

from kibitzbot.index.query import IssueIndex
from kibitzbot.index.records import ItemView, LinkedPullRequest
from kibitzbot.replay.clone import (
    ReplayCloneError,
    SourceClones,
    first_parent,
    on_branch,
    pull_request_commits,
    resolve,
    same_content,
)
from kibitzbot.store import ReplaySample

FILING_WINDOW = timedelta(seconds=60)
"""Labels added this soon after an issue was filed came with it (its issue template)."""


def select_sample(
    index: IssueIndex, sources: SourceClones, repo: str, number: int, now: datetime
) -> ReplaySample:
    """The issue as a Replay sample; ``excluded`` says why when it cannot be run."""
    current = index.view(repo, number, None)
    if current is None:
        return _excluded(repo, number, now, "not in the issue index")
    # Neither cut precedes the creation time, so both views exist.
    filed = cast(ItemView, index.view(repo, number, current.created_at))
    at_filing = cast(ItemView, index.view(repo, number, current.created_at + FILING_WINDOW))
    sample = ReplaySample(
        repo=repo,
        number=number,
        title=filed.title,
        body=filed.body,
        author=filed.author,
        created_at=current.created_at,
        labels=current.labels,
        filed_labels=at_filing.labels,
        fix_pr=None,
        merge_commit=None,
        pre_fix_commit=None,
        pr_commits=(),
        excluded=None,
        selected_at=now,
    )

    def exclude(reason: str) -> ReplaySample:
        return replace(sample, excluded=reason)

    if current.is_pull_request:
        return exclude("a pull request, not an issue")
    if current.state != "closed":
        return exclude("not closed")
    fix = _fix(index, repo, current)
    if isinstance(fix, str):
        return exclude(fix)
    pr, merge = fix
    sample = replace(sample, fix_pr=pr)
    source, tip = sources(repo)
    try:
        merge = resolve(source, merge)
    except ReplayCloneError:
        merge = ""
    if not merge or not on_branch(source, merge, tip):
        return exclude(
            f"fix pull request #{pr}: its merge commit {fix[1]} is not in the default"
            " branch's history"
        )
    try:
        pre_fix = first_parent(source, merge)
    except ReplayCloneError as exc:
        return exclude(f"fix pull request #{pr}: {exc}")
    sample = replace(
        sample,
        merge_commit=merge,
        pre_fix_commit=pre_fix,
        pr_commits=pull_request_commits(source, merge),
    )
    if filed.body is None:
        return exclude("the issue text as filed cannot be rebuilt (withheld by the issue index)")
    if same_content(source, pre_fix, merge):
        return exclude(
            f"fix pull request #{pr}: its merge commit has the same content as its first"
            " parent, so the pre-fix and post-fix versions do not differ (for example, the"
            " fix reached the default branch through another pull request first)"
        )
    return sample


def _fix(index: IssueIndex, repo: str, issue: ItemView) -> tuple[int, str] | str:
    """The fix pull request and its merge commit, or why there is none."""
    merged: list[tuple[LinkedPullRequest, str]] = []
    for link in issue.linked_pull_requests:
        if link.repo.casefold() != repo.casefold() or link.state != "merged":
            continue
        pr = index.view(repo, link.number, None)
        if pr is not None and pr.merge_commit:
            merged.append((link, pr.merge_commit))
    levels = [
        [m for m in merged if m[0].via == "closed"],
        [m for m in merged if issue.closed_by_commit and m[1] == issue.closed_by_commit],
        [m for m in merged if m[0].via == "connected"],
    ]
    for level in levels:
        if len(level) == 1:
            link, merge = level[0]
            return link.number, merge
        if len(level) > 1:
            numbers = ", ".join(f"#{link.number}" for link, _ in level)
            return f"ambiguous fix: several merged pull requests ({numbers})"
    return "no merged fix pull request closed or is linked to the issue"


def _excluded(repo: str, number: int, now: datetime, reason: str) -> ReplaySample:
    return ReplaySample(
        repo=repo,
        number=number,
        title="",
        body=None,
        author="",
        created_at=now,
        labels=(),
        filed_labels=(),
        fix_pr=None,
        merge_commit=None,
        pre_fix_commit=None,
        pr_commits=(),
        excluded=reason,
        selected_at=now,
    )
