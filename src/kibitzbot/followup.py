"""Follow-up rules that need no I/O: the batch as the agent sees it, the stop check, the
label change of a new Classification and the reply language.

The workflow (``kibitzbot.workflow``) applies a Follow-up Verdict with these. Its fields
combine: a verified Maintainer stop wins over everything else; otherwise the
Classification change, the new Reproduction and the reply are carried out in that order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from kibitzbot.drafts import WriteKind, WriteOp
from kibitzbot.issue import ChangeKind, Issue, IssueChange
from kibitzbot.profile import ProjectProfile
from kibitzbot.render import detect_language
from kibitzbot.store import FollowUpEvent
from kibitzbot.trigger import is_maintainer
from kibitzbot.verdict import FollowUpVerdict, MaintainerStop, Primary

STOP_PRIMARY = {
    MaintainerStop.INTENDED_DESIGN: Primary.WONTFIX,
    MaintainerStop.NOT_AN_ISSUE: Primary.INVALID,
}
"""The Classification a verified Maintainer stop changes the issue to."""


def batch_changes(events: Sequence[FollowUpEvent]) -> tuple[IssueChange, ...]:
    """The batch as one change per comment (its latest text) and at most one body edit.

    A comment created and then edited within the batch stays a new comment.
    """
    changes: dict[tuple[str, int], IssueChange] = {}
    for event in events:
        kind = ChangeKind(event.kind)
        key = ("body", 0) if kind is ChangeKind.BODY_EDITED else ("comment", event.comment_id)
        earlier = changes.pop(key, None)
        if earlier is not None and earlier.kind is ChangeKind.COMMENT:
            kind = ChangeKind.COMMENT
        changes[key] = IssueChange(
            kind, event.actor, event.association, event.body, event.comment_id
        )
    return tuple(changes.values())


_CHANGE_HEADINGS = {
    ChangeKind.COMMENT: "new comment",
    ChangeKind.COMMENT_EDITED: "edited comment",
    ChangeKind.BODY_EDITED: "issue body edited",
}


def format_changes(issue: Issue) -> str:
    """The batch for the Follow-up prompt: each change headed by id, author and relation."""
    parts = []
    for change in issue.changes:
        role = "Reporter" if change.author.casefold() == issue.author.casefold() else "other"
        if is_maintainer(change.author_association):
            role = "Maintainer"
        heading = f"[{_CHANGE_HEADINGS[change.kind]}"
        if change.kind is not ChangeKind.BODY_EDITED:
            heading += f" id={change.comment_id}"
        heading += f" by {change.author} ({change.author_association}, {role})]"
        parts.append(f"{heading}\n{change.body.strip()}")
    return "\n\n".join(parts) if parts else "(no changes)"


def latest_human_text(issue: Issue) -> str:
    """The latest comment not written by a bot account, else the issue body."""
    for comment in reversed(issue.comments):
        if not comment.author.endswith("[bot]"):
            return comment.body
    return issue.body


def follow_up_language(issue: Issue) -> str:
    """The language a Follow-up reply follows: that of the latest human comment."""
    return detect_language(latest_human_text(issue))


@dataclass(frozen=True, slots=True)
class StopCheck:
    stop: MaintainerStop | None
    """The verified stop, or ``None`` when there is none."""
    rejected: str | None = None
    """Why a stop the Verdict claimed was not accepted."""


def verify_stop(verdict: FollowUpVerdict, batch: Sequence[IssueChange]) -> StopCheck:
    """Accept the Verdict's stop only when it rests on a Maintainer's own words in the batch.

    ``stop_source_comment_id`` must name a comment of this batch by an OWNER, MEMBER or
    COLLABORATOR, and ``stop_quote`` must appear verbatim in that comment. Whether those
    words really ask to stop remains the agent's judgment, so the confirmation quotes them.
    """
    if verdict.maintainer_stop is MaintainerStop.NONE:
        return StopCheck(None)
    source = next(
        (
            change
            for change in batch
            if change.kind is not ChangeKind.BODY_EDITED
            and change.comment_id == verdict.stop_source_comment_id
        ),
        None,
    )
    if source is None:
        return StopCheck(None, "stop_source_comment_id is not a comment of this batch")
    if not is_maintainer(source.author_association):
        return StopCheck(None, "the stop comment is not by a Maintainer")
    quote = verdict.stop_quote.strip()
    if not quote:
        return StopCheck(None, "stop_quote is empty")
    if quote not in source.body:
        return StopCheck(None, "stop_quote does not appear in the stop comment")
    return StopCheck(verdict.maintainer_stop)


def relabel(profile: ProjectProfile, old: str | None, new: Primary) -> list[WriteOp]:
    """Label writes for a Classification change from ``old`` to ``new``.

    Labels are compared after the profile's mapping: when both map to the same label (or
    neither maps to one) nothing is written. Otherwise the label mapped to ``old`` is
    removed (the publisher keeps only a label kibitzbot itself added) and the one mapped to
    ``new`` is added. No other label is touched.
    """
    before = profile.label_for(old) if old else None
    after = profile.label_for(new.value)
    if (before or "").casefold() == (after or "").casefold():
        return []
    writes = []
    if before:
        writes.append(WriteOp(WriteKind.UNLABEL, {"labels": [before]}))
    if after:
        writes.append(WriteOp(WriteKind.LABELS, {"labels": [after]}))
    return writes
