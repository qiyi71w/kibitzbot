"""Keeping the issue index current: fetching items from GitHub, webhook refreshes and
periodic reconciliation.

Reads stay within the App's Issues (read) and Metadata permissions. Per item:

- ``GET /repos/<repo>/issues/<n>`` (or the entry of the issues listing): title, body,
  state, state reason, labels, author, creation and update times; ``pull_request`` marks
  a pull request and carries ``merged_at``.
- ``GET /repos/<repo>/issues/<n>/timeline``: comments (``commented``), ``labeled`` /
  ``unlabeled``, ``renamed`` (old and new title), ``closed`` (``commit_id`` when a commit
  closed it) / ``reopened``, ``cross-referenced`` (the pull request that mentioned the
  item, with its merge and close times), ``referenced`` (commit), and on pull requests
  ``merged`` (``commit_id`` is the merge commit).
- GraphQL ``issueOrPullRequest``: ``lastEditedAt`` and ``userContentEdits`` (every
  revision's full text, oldest first is the original) of the body and of each comment,
  plus ``ClosedEvent`` (``stateReason``, ``closer``: pull request or commit) and
  ``ConnectedEvent`` / ``DisconnectedEvent`` (pull requests linked in the sidebar). When
  GraphQL gives nothing for an item, a text counts as possibly edited up to the item's
  (or comment's) ``updated_at`` and has no history, so it is withheld for any earlier
  cutoff.

An App without the Pull requests permission does not see pull requests in the issues
listing, so reconciliation fetches the numbers the listing skips one by one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from kibitzbot.github import GitHubError
from kibitzbot.index.records import (
    CommentRecord,
    Event,
    EventKind,
    ItemRecord,
    Revision,
    Text,
)
from kibitzbot.index.store import IndexStore

log = logging.getLogger(__name__)

RECONCILE_MARGIN = timedelta(minutes=10)
"""Incremental reconciliation re-reads items updated this long before the last one began."""


class IndexReader(Protocol):
    """Read access to GitHub: REST below ``/repos/<repo>`` plus GraphQL.
    ``kibitzbot.github.GitHubApp`` implements it."""

    def get(self, repo: str, path: str, params: Mapping[str, Any] | None = None) -> Any: ...

    def graphql(
        self, repo: str, query: str, variables: Mapping[str, Any]
    ) -> Mapping[str, Any] | None: ...


_PAGE = 100


def _pages(
    reader: IndexReader, repo: str, path: str, params: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = reader.get(repo, path, {**(params or {}), "per_page": _PAGE, "page": page})
        items.extend(batch)
        if len(batch) < _PAGE:
            return items
        page += 1


_EDITS = "userContentEdits(first: 100) { pageInfo { hasNextPage } nodes { editedAt diff } }"
_PR_FIELDS = "number repository { nameWithOwner } mergedAt closedAt"
_THREAD = f"""
  body lastEditedAt {_EDITS}
  comments(first: 100) {{ nodes {{ databaseId body lastEditedAt {_EDITS} }} }}
  timelineItems(first: 100, itemTypes: [CLOSED_EVENT, CONNECTED_EVENT, DISCONNECTED_EVENT]) {{
    nodes {{
      __typename
      ... on ClosedEvent {{ createdAt stateReason
        closer {{ __typename ... on PullRequest {{ {_PR_FIELDS} }} ... on Commit {{ oid }} }} }}
      ... on ConnectedEvent {{ createdAt subject {{ ... on PullRequest {{ {_PR_FIELDS} }} }} }}
      ... on DisconnectedEvent {{ createdAt subject {{ ... on PullRequest {{ {_PR_FIELDS} }} }} }}
    }}
  }}
"""
THREAD_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{
    issueOrPullRequest(number: $number) {{
      __typename
      ... on Issue {{ {_THREAD} }}
      ... on PullRequest {{ {_THREAD} }}
    }}
  }}
}}
"""


def fetch_item(
    reader: IndexReader,
    repo: str,
    number: int,
    fetched_at: datetime,
    issue: Mapping[str, Any] | None = None,
) -> ItemRecord | None:
    """The item's record, ``None`` when it no longer exists. ``issue`` is its entry from
    the issues listing, saving one request."""
    if issue is None:
        try:
            issue = reader.get(repo, f"/issues/{number}")
        except GitHubError as exc:
            if exc.status in (404, 410):
                return None
            raise
        if not isinstance(issue, Mapping) or issue.get("number") != number:
            return None
    timeline = _pages(reader, repo, f"/issues/{number}/timeline")
    thread = _thread(reader, repo, number)

    updated_at = _time(issue["updated_at"])
    body = _text(issue.get("body") or "", updated_at, thread)

    edited_comments = {
        node["databaseId"]: node
        for node in ((thread or {}).get("comments") or {}).get("nodes") or []
        if node
    }
    comments = []
    events: list[Event] = []
    for item in timeline:
        kind = item.get("event")
        if kind == "commented":
            comments.append(
                CommentRecord(
                    id=item["id"],
                    author=_login(item.get("user")),
                    association=item.get("author_association", "NONE"),
                    created_at=_time(item["created_at"]),
                    body=_text(
                        item.get("body") or "",
                        _time(item.get("updated_at") or item["created_at"]),
                        edited_comments.get(item["id"]),
                    ),
                )
            )
            continue
        event = _event(kind, item)
        if event is not None:
            events.append(event)
    events = _merge_graphql_events(events, thread)

    pull_request = issue.get("pull_request")
    return ItemRecord(
        repo=repo,
        number=number,
        is_pull_request=pull_request is not None,
        author=_login(issue.get("user")),
        created_at=_time(issue["created_at"]),
        title=issue.get("title") or "",
        body=body,
        state=issue["state"],
        state_reason=issue.get("state_reason"),
        labels=tuple(label["name"] for label in issue.get("labels") or []),
        updated_at=updated_at,
        fetched_at=fetched_at,
        comments=tuple(comments),
        events=tuple(sorted(events, key=lambda e: e.at)),
    )


def _thread(reader: IndexReader, repo: str, number: int) -> Mapping[str, Any] | None:
    owner, name = repo.split("/", 1)
    response = reader.graphql(repo, THREAD_QUERY, {"owner": owner, "name": name, "number": number})
    if not response:
        return None
    if response.get("errors"):
        log.warning("%s#%s: GraphQL errors: %s", repo, number, response["errors"])
    data = response.get("data") or {}
    return ((data.get("repository") or {}).get("issueOrPullRequest")) or None


def _text(current: str, bound: datetime, node: Mapping[str, Any] | None) -> Text:
    """A text; ``node`` is its GraphQL object (body, ``lastEditedAt``, edits) if fetched."""
    if node is None or "lastEditedAt" not in node:
        return Text(current, bound)
    last = node.get("lastEditedAt")
    edits = node.get("userContentEdits") or {}
    revisions: tuple[Revision, ...] | None = None
    if not (edits.get("pageInfo") or {}).get("hasNextPage"):
        revisions = tuple(
            sorted(
                (
                    Revision(_time(e["editedAt"]), e.get("diff"))
                    for e in edits.get("nodes") or []
                    if e and e.get("editedAt")
                ),
                key=lambda r: r.edited_at,
            )
        )
    return Text(
        node.get("body") if node.get("body") is not None else current,
        _time(last) if last else None,
        revisions,
    )


def _event(kind: str | None, item: Mapping[str, Any]) -> Event | None:
    at = item.get("created_at")
    if at is None:
        return None
    when = _time(at)
    if kind in ("labeled", "unlabeled"):
        return Event(EventKind(kind), when, label=(item.get("label") or {}).get("name", ""))
    if kind == "renamed":
        rename = item.get("rename") or {}
        return Event(
            EventKind.RENAMED,
            when,
            title_from=rename.get("from", ""),
            title_to=rename.get("to", ""),
        )
    if kind == "closed":
        return Event(EventKind.CLOSED, when, commit=item.get("commit_id") or "")
    if kind == "reopened":
        return Event(EventKind.REOPENED, when)
    if kind == "referenced" and item.get("commit_id"):
        return Event(EventKind.REFERENCED, when, commit=item["commit_id"])
    if kind == "merged":
        return Event(EventKind.MERGED, when, commit=item.get("commit_id") or "")
    if kind == "cross-referenced":
        source = (item.get("source") or {}).get("issue") or {}
        pull_request = source.get("pull_request")
        if pull_request is None:
            return None
        return Event(
            EventKind.CROSS_REFERENCED,
            when,
            pr_repo=(source.get("repository") or {}).get("full_name", ""),
            pr_number=source.get("number", 0),
            pr_merged_at=_time_or_none(pull_request.get("merged_at")),
            pr_closed_at=_time_or_none(source.get("closed_at")),
        )
    return None


def _merge_graphql_events(events: list[Event], thread: Mapping[str, Any] | None) -> list[Event]:
    """Close reasons and closers from GraphQL onto the timeline's ``closed`` events, plus
    the sidebar links only GraphQL reports."""
    nodes = [n for n in ((thread or {}).get("timelineItems") or {}).get("nodes") or [] if n]
    closes = {_time(n["createdAt"]): n for n in nodes if n.get("__typename") == "ClosedEvent"}
    merged: list[Event] = []
    for event in events:
        node = closes.get(event.at) if event.kind is EventKind.CLOSED else None
        if node is None:
            merged.append(event)
            continue
        closer = node.get("closer") or {}
        reason = node.get("stateReason")
        merged.append(
            Event(
                EventKind.CLOSED,
                event.at,
                reason=reason.lower() if reason else None,
                commit=closer.get("oid") or event.commit,
                **_pr_fields(closer if closer.get("__typename") == "PullRequest" else {}),
            )
        )
    for node in nodes:
        kind = {
            "ConnectedEvent": EventKind.CONNECTED,
            "DisconnectedEvent": EventKind.DISCONNECTED,
        }.get(node.get("__typename", ""))
        subject = node.get("subject") or {}
        if kind is not None and subject.get("number"):
            merged.append(Event(kind, _time(node["createdAt"]), **_pr_fields(subject)))
    return merged


def _pr_fields(node: Mapping[str, Any]) -> dict[str, Any]:
    if not node.get("number"):
        return {}
    return {
        "pr_repo": (node.get("repository") or {}).get("nameWithOwner", ""),
        "pr_number": node["number"],
        "pr_merged_at": _time_or_none(node.get("mergedAt")),
        "pr_closed_at": _time_or_none(node.get("closedAt")),
    }


def _login(user: Mapping[str, Any] | None) -> str:
    return (user or {}).get("login") or "ghost"


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _time_or_none(value: str | None) -> datetime | None:
    return _time(value) if value else None


@dataclass(frozen=True, slots=True)
class SyncReport:
    repo: str
    complete: bool
    """A complete pass over the history (the first one is the backfill)."""
    fetched: int
    removed: int


class IndexSync:
    """Writes the index: single-item refreshes (webhooks) and reconciliation.

    ``reader`` decides how each repository is read; the index's query side never holds
    GitHub credentials.
    """

    def __init__(
        self, store: IndexStore, reader: IndexReader, clock: Callable[[], datetime]
    ) -> None:
        self.store = store
        self.reader = reader
        self._clock = clock

    def mark(self, repo: str, number: int) -> None:
        """A webhook reported a change: refresh the item at the next ``refresh_marked``."""
        self.store.mark(repo, number, self._clock())

    def refresh(self, repo: str, number: int) -> bool:
        """Fetch one item again; ``False`` when it is gone (and removed from the index)."""
        started = self._clock()
        record = fetch_item(self.reader, repo, number, started)
        if record is None:
            self.store.delete(repo, number, started)
            return False
        self.store.put(record)
        return True

    def refresh_marked(self) -> int:
        """Refresh every marked item; a failure leaves the rest marked for the next call."""
        marked = self.store.marked()
        for repo, number in marked:
            self.refresh(repo, number)
        return len(marked)

    def reconcile(self, repo: str, *, full: bool = False) -> SyncReport:
        """Bring ``repo`` up to date. The first reconciliation (or ``full``) walks the whole
        history; later ones re-read what changed since the previous one began."""
        started = self._clock()
        state = self.store.sync_state(repo)
        last = state.reconciled_at
        complete = full or state.backfilled_at is None or last is None
        params: dict[str, Any] = {"state": "all", "sort": "updated", "direction": "asc"}
        if not complete and last is not None:
            params["since"] = (last - RECONCILE_MARGIN).strftime("%Y-%m-%dT%H:%M:%SZ")
        known = self.store.numbers(repo)
        previous_max = max(known, default=0)
        fetched = removed = 0
        listed: set[int] = set()
        for issue in _pages(self.reader, repo, "/issues", params):
            number = int(issue["number"])
            record = fetch_item(self.reader, repo, number, self._clock(), issue)
            if record is not None:
                self.store.put(record)
                fetched += 1
            listed.add(number)
        top = max([*listed, previous_max], default=0)
        if complete:
            unlisted: Iterable[int] = (n for n in range(1, top + 1) if n not in listed)
        else:
            open_pull_requests = [n for n, open_pr in known.items() if open_pr]
            unlisted = sorted(
                {n for n in range(previous_max + 1, top + 1) if n not in listed}
                | (set(open_pull_requests) - listed)
            )
        for number in unlisted:
            if self.refresh(repo, number):
                fetched += 1
            elif number in known:
                removed += 1
        number = top + 1
        while self.refresh(repo, number):
            fetched += 1
            number += 1
        self.store.set_synced(repo, started, complete=complete)
        return SyncReport(repo, complete, fetched, removed)
