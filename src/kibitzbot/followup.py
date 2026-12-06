"""Follow-up rules that need no I/O: the batch (and the comments a triage after a reopen
reads) as the agent sees it, the stop check, the label change of a new Classification and
the reply language.

The workflow (``kibitzbot.workflow``) applies a Follow-up Verdict with these. Its fields
combine: a verified Maintainer stop wins over everything else; otherwise the
Classification change, the new Reproduction and the reply are carried out in that order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from kibitzbot.drafts import WriteKind, WriteOp
from kibitzbot.issue import ChangeKind, Issue, IssueChange, IssueComment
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


def _role(author: str, association: str, issue: Issue) -> str:
    """``author``'s role in the thread: Maintainer, Reporter or other."""
    if is_maintainer(association):
        return "Maintainer"
    return "Reporter" if author.casefold() == issue.author.casefold() else "other"


def format_changes(issue: Issue) -> str:
    """The batch for the Follow-up prompt: each change headed by id, author and relation."""
    parts = []
    for change in issue.changes:
        heading = f"[{_CHANGE_HEADINGS[change.kind]}"
        if change.kind is not ChangeKind.BODY_EDITED:
            heading += f" id={change.comment_id}"
        role = _role(change.author, change.author_association, issue)
        heading += f" by {change.author} ({change.author_association}, {role})]"
        parts.append(f"{heading}\n{change.body.strip()}")
    return "\n\n".join(parts) if parts else "(no changes)"


_CUT = "\n[the rest of this comment is left out: too long]"


def format_comments(issue: Issue, limit: int) -> str:
    """``issue.comments`` for the Classification prompt in at most ``limit`` UTF-8 bytes,
    each headed by id, author and relation: the Reporter's comment that queued kibitzbot's
    reopen first, the others oldest first; ``""`` when none fits.

    When they do not all fit, comments are taken in order of importance (that comment first,
    then the Reporter's and Maintainers' before other people's, newer before older) while
    they fit; the first that does not is cut short to the room left, if that holds its
    heading and some of its text, and the rest are left out, counted in a note at the top.
    Room for the note goes before every comment but the one that queued the reopen: that one
    is kept, whole or cut, without the note if both do not fit."""
    trigger = issue.reopened.comment if issue.reopened is not None else 0
    parts: list[str] = []
    first: list[bool] = []
    for c in issue.comments:
        role = _role(c.author, c.author_association, issue)
        parts.append(
            f"[comment id={c.id} by {c.author} ({c.author_association}, {role})]\n{c.body.strip()}"
        )
        first.append(role != "other")

    def note(kept: int) -> str:
        left = len(parts) - kept
        return f"[{left} comment(s) left out: too long]\n\n" if left else ""

    kept: dict[int, str] = {}
    size = 0  # the kept comments with the separators between them
    for i in sorted(
        range(len(parts)),
        key=lambda i: (issue.comments[i].id != trigger, not first[i], -i),
    ):
        separator = 2 if kept else 0
        grown = size + separator + len(parts[i].encode())
        noted = len(note(len(kept) + 1).encode())
        pinned = issue.comments[i].id == trigger
        if grown + noted <= limit or (pinned and grown <= limit):
            kept[i] = parts[i]
            size = grown
            continue
        room = limit - size - separator - len(_CUT.encode())
        heading = len(parts[i].split("\n", 1)[0].encode()) + 1
        text = parts[i].encode()[: max(room - noted, 0)].decode(errors="ignore")
        if len(text.encode()) <= heading and pinned:
            text = parts[i].encode()[: max(room, 0)].decode(errors="ignore")
        if len(text.encode()) > heading:
            kept[i] = text + _CUT
            size += separator + len(kept[i].encode())
        break
    if not kept:
        return ""
    order = sorted(kept, key=lambda i: (issue.comments[i].id != trigger, i))
    shown = "\n\n".join(kept[i] for i in order)
    head = note(len(kept))
    return head + shown if size + len(head.encode()) <= limit else shown


def human_comments(issue: Issue) -> tuple[IssueComment, ...]:
    """The comments not written by a bot account."""
    return tuple(c for c in issue.comments if not c.author.endswith("[bot]"))


def latest_human_text(issue: Issue) -> str:
    """The latest comment not written by a bot account, else the issue body."""
    comments = human_comments(issue)
    return comments[-1].body if comments else issue.body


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
