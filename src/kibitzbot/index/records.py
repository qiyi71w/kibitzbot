"""What the issue index stores per issue or pull request, and its state at a cutoff.

A record is one snapshot of an item as GitHub returned it (current values) plus the
history needed to walk back from it: timeline events and, where available, the edit
history of each text. ``reconstruct`` turns a record into the item as it stood at a
cutoff time:

- the item is invisible when it was created after the cutoff;
- title, labels and state are walked back from the current values through the
  ``renamed``, ``labeled``/``unlabeled`` and ``closed``/``reopened`` events after the cutoff;
- comments created after the cutoff are dropped;
- linked pull requests, closing references and referencing commits keep only the links
  that existed at the cutoff, with the pull request's state at that time;
- a text (issue body or comment) edited after the cutoff is rebuilt from its edit
  history; without that history, or when the revision in force at the cutoff was
  deleted, the text is withheld. The current text is never returned for a text that may
  have changed after the cutoff.

``as_of=None`` means no cutoff: the item as last fetched.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

WITHHELD = "edited after the cutoff; the text at the cutoff is not available"
"""Reason given in place of a withheld text."""


class EventKind(StrEnum):
    LABELED = "labeled"
    UNLABELED = "unlabeled"
    RENAMED = "renamed"
    CLOSED = "closed"
    REOPENED = "reopened"
    CROSS_REFERENCED = "cross-referenced"
    """A pull request mentioned this item."""
    CONNECTED = "connected"
    """A pull request was linked to this item (Development sidebar)."""
    DISCONNECTED = "disconnected"
    REFERENCED = "referenced"
    """A commit referenced this item."""
    MERGED = "merged"
    """This pull request was merged."""


@dataclass(frozen=True, slots=True)
class Revision:
    edited_at: datetime
    """When this revision became the text (the oldest one is the original)."""
    text: str | None
    """``None``: GitHub deleted this revision from the history."""


@dataclass(frozen=True, slots=True)
class Text:
    """A text and what is known about its edits."""

    current: str
    edited_bound: datetime | None
    """No edit after this time: the exact last edit, or an upper bound such as the
    ``updated_at`` of the item. ``None`` when the text is known never to have been edited."""
    revisions: tuple[Revision, ...] | None = None
    """Complete edit history, oldest first; ``None`` when not available."""

    def at(self, cutoff: datetime | None) -> str | None:
        """The text at ``cutoff``; ``None`` when it cannot be established."""
        if cutoff is None or self.edited_bound is None or self.edited_bound <= cutoff:
            return self.current
        if self.revisions is None:
            return None
        in_force = None
        for revision in self.revisions:
            if revision.edited_at <= cutoff:
                in_force = revision
        return in_force.text if in_force is not None else None


@dataclass(frozen=True, slots=True)
class CommentRecord:
    id: int
    author: str
    association: str
    created_at: datetime
    body: Text


@dataclass(frozen=True, slots=True)
class Event:
    kind: EventKind
    at: datetime
    label: str = ""
    """labeled / unlabeled."""
    title_from: str = ""
    """renamed."""
    title_to: str = ""
    """renamed."""
    reason: str | None = None
    """closed: ``completed``, ``not_planned``, ``duplicate``...; ``None`` when unknown."""
    pr_repo: str = ""
    """cross-referenced / connected / disconnected / closed by a pull request."""
    pr_number: int = 0
    pr_merged_at: datetime | None = None
    pr_closed_at: datetime | None = None
    commit: str = ""
    """referenced / merged / closed by a commit."""


@dataclass(frozen=True, slots=True)
class ItemRecord:
    repo: str
    number: int
    is_pull_request: bool
    author: str
    created_at: datetime
    title: str
    body: Text
    state: str
    """Current ``open`` or ``closed``."""
    state_reason: str | None
    labels: tuple[str, ...]
    updated_at: datetime
    fetched_at: datetime
    comments: tuple[CommentRecord, ...] = ()
    events: tuple[Event, ...] = ()
    """Timeline events in time order."""


@dataclass(frozen=True, slots=True)
class LinkedPullRequest:
    repo: str
    number: int
    linked_at: datetime
    via: str
    """``mentioned`` (cross-reference), ``connected`` or ``closed`` (closed this item)."""
    state: str
    """``open``, ``closed`` or ``merged`` at the cutoff."""


@dataclass(frozen=True, slots=True)
class CommentView:
    id: int
    author: str
    association: str
    created_at: datetime
    body: str | None
    """``None``: withheld."""


@dataclass(frozen=True, slots=True)
class ItemView:
    """An issue or pull request as it stood at ``as_of``."""

    repo: str
    number: int
    is_pull_request: bool
    author: str
    created_at: datetime
    title: str
    body: str | None
    """``None``: withheld (see ``WITHHELD``)."""
    state: str
    state_reason: str | None
    closed_at: datetime | None
    labels: tuple[str, ...]
    comments: tuple[CommentView, ...]
    linked_pull_requests: tuple[LinkedPullRequest, ...]
    closed_by_commit: str
    """Commit whose push closed the item (``""`` when none or not closed at the cutoff)."""
    referencing_commits: tuple[str, ...]
    merged_at: datetime | None
    """Pull requests: when merged, if merged by the cutoff."""
    merge_commit: str
    """Pull requests: the merge commit, if merged by the cutoff."""
    as_of: datetime | None


def reconstruct(record: ItemRecord, as_of: datetime | None) -> ItemView | None:
    """``record`` at ``as_of``; ``None`` when it did not exist yet."""
    if as_of is not None and record.created_at > as_of:
        return None

    def visible(event: Event) -> bool:
        return as_of is None or event.at <= as_of

    events = sorted(record.events, key=lambda e: e.at)
    past = [e for e in events if visible(e)]
    later = [e for e in events if not visible(e)]

    title = record.title
    renames = [e for e in later if e.kind is EventKind.RENAMED]
    if renames:
        title = renames[0].title_from

    labels = {label.casefold(): label for label in record.labels}
    for event in reversed(later):
        if event.kind is EventKind.LABELED:
            labels.pop(event.label.casefold(), None)
        elif event.kind is EventKind.UNLABELED:
            labels[event.label.casefold()] = event.label

    state, reason, closed_at, closed_by_commit = "open", None, None, ""
    closer: Event | None = None
    state_events = [e for e in events if e.kind in (EventKind.CLOSED, EventKind.REOPENED)]
    for event in past:
        if event.kind is EventKind.CLOSED:
            state, reason, closed_at, closer = "closed", event.reason, event.at, event
        elif event.kind is EventKind.REOPENED:
            state, reason, closed_at, closer = "open", None, None, None
    if closer is not None:
        closed_by_commit = closer.commit
        if reason is None and closer is state_events[-1] and record.state == "closed":
            # The close still in force today: its reason is the item's current one.
            reason = record.state_reason

    links: dict[tuple[str, int], LinkedPullRequest] = {}
    for event in past:
        key = (event.pr_repo.casefold(), event.pr_number)
        if event.kind is EventKind.DISCONNECTED:
            if key in links and links[key].via == "connected":
                del links[key]
            continue
        via = {
            EventKind.CROSS_REFERENCED: "mentioned",
            EventKind.CONNECTED: "connected",
        }.get(event.kind)
        if event.kind is EventKind.CLOSED and event.pr_number and event is closer:
            via = "closed"
        if via is None or not event.pr_number:
            continue
        if key in links and via == "mentioned":
            continue
        links[key] = LinkedPullRequest(
            repo=event.pr_repo,
            number=event.pr_number,
            linked_at=links[key].linked_at if key in links else event.at,
            via=via,
            state=_pull_request_state(event, as_of),
        )

    referencing = tuple(dict.fromkeys(e.commit for e in past if e.kind is EventKind.REFERENCED))
    merged = next((e for e in past if e.kind is EventKind.MERGED), None)

    comments = tuple(
        CommentView(c.id, c.author, c.association, c.created_at, c.body.at(as_of))
        for c in sorted(record.comments, key=lambda c: (c.created_at, c.id))
        if as_of is None or c.created_at <= as_of
    )
    return ItemView(
        repo=record.repo,
        number=record.number,
        is_pull_request=record.is_pull_request,
        author=record.author,
        created_at=record.created_at,
        title=title,
        body=record.body.at(as_of),
        state=state,
        state_reason=reason,
        closed_at=closed_at,
        labels=tuple(sorted(labels.values(), key=str.casefold)),
        comments=comments,
        linked_pull_requests=tuple(links.values()),
        closed_by_commit=closed_by_commit,
        referencing_commits=referencing,
        merged_at=merged.at if merged else None,
        merge_commit=merged.commit if merged else "",
        as_of=as_of,
    )


def _pull_request_state(event: Event, as_of: datetime | None) -> str:
    if event.pr_merged_at is not None and (as_of is None or event.pr_merged_at <= as_of):
        return "merged"
    if event.pr_closed_at is not None and (as_of is None or event.pr_closed_at <= as_of):
        return "closed"
    return "open"
