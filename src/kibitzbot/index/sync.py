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
  ``ConnectedEvent`` / ``DisconnectedEvent`` (pull requests linked in the sidebar). Every
  connection (comments, timeline items, edit histories) is read page by page to its end.
  When GraphQL has no record of an item or a comment, a text counts as possibly edited up
  to the item's (or comment's) ``updated_at`` and has no history, so it is withheld for any
  earlier cutoff; so is a text whose edit history cannot be read to its end. An item whose
  first GraphQL query reports errors and lacks its close and link events (the item, its
  repository or its timeline nulled), or whose close and link events cannot be read to the
  end, is not stored: the fetch fails and the item is fetched again later.

An App without the Pull requests permission does not see pull requests in the issues
listing, so reconciliation fetches the numbers the listing skips one by one, and past its
last number up to one that does not exist (or ``TAIL_PROBE_FAILURES`` failures in a row).

Each record carries the time its REST data was read. A record never replaces one read
later (or one with a later ``updated_at``), so a reconciliation working from an older
listing cannot undo a webhook refresh. An item whose fetch fails keeps (or, during
reconciliation, gets) a refresh mark while the other items go on. Below the index's
``rate_floor`` webhook refreshes are postponed at once, keeping their marks (``GitHubApp``
raises ``RateLimited``, also before looking up a repository's installation);
reconciliation waits for the reset instead.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

import httpx

from kibitzbot.github import GitHubError, RateLimited, RepoReader, read_pages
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
TAIL_PROBE_FAILURES = 5
"""Reconciliation probes the numbers past the listing (pull requests it does not show) up
to the first that does not exist, or until this many in a row fail. One item that keeps
failing (marked, like every failure) then does not hide the ones after it, while a lost
connection costs a handful of failed requests and marks rather than an endless probe; the
numbers past the run are probed again at the next reconciliation."""


class IndexReader(RepoReader, Protocol):
    """``RepoReader`` plus GraphQL; ``kibitzbot.github.GitHubApp`` implements it."""

    def graphql(
        self, repo: str, query: str, variables: Mapping[str, Any]
    ) -> Mapping[str, Any] | None: ...

    def forget_installations(self) -> None:
        """Installations changed: choose each repository's reading installation afresh."""
        ...


_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_EDIT_NODES = f"{_PAGE_INFO} nodes {{ editedAt diff }}"
_EDITS = f"userContentEdits(first: 100) {{ {_EDIT_NODES} }}"
_COMMENT_NODES = f"{_PAGE_INFO} nodes {{ id databaseId body lastEditedAt {_EDITS} }}"
_PR_FIELDS = "number repository { nameWithOwner } mergedAt closedAt"
_TIMELINE_TYPES = "itemTypes: [CLOSED_EVENT, CONNECTED_EVENT, DISCONNECTED_EVENT]"
_TIMELINE_NODES = f"""{_PAGE_INFO}
    nodes {{
      __typename
      ... on ClosedEvent {{ createdAt stateReason
        closer {{ __typename ... on PullRequest {{ {_PR_FIELDS} }} ... on Commit {{ oid }} }} }}
      ... on ConnectedEvent {{ createdAt subject {{ ... on PullRequest {{ {_PR_FIELDS} }} }} }}
      ... on DisconnectedEvent {{ createdAt subject {{ ... on PullRequest {{ {_PR_FIELDS} }} }} }}
    }}"""


def _item_query(operation: str, fields: str, *, paged: bool) -> str:
    after = ", $after: String" if paged else ""
    return f"""
query {operation}($owner: String!, $name: String!, $number: Int!{after}) {{
  repository(owner: $owner, name: $name) {{
    issueOrPullRequest(number: $number) {{
      __typename
      ... on Issue {{ {fields} }}
      ... on PullRequest {{ {fields} }}
    }}
  }}
}}
"""


THREAD_QUERY = _item_query(
    "Thread",
    f"""
  body lastEditedAt {_EDITS}
  comments(first: 100) {{ {_COMMENT_NODES} }}
  timelineItems(first: 100, {_TIMELINE_TYPES}) {{ {_TIMELINE_NODES} }}
""",
    paged=False,
)
"""First page of every connection; the ``*_PAGE`` queries read the following pages."""
COMMENTS_PAGE = _item_query(
    "ThreadComments", f"comments(first: 100, after: $after) {{ {_COMMENT_NODES} }}", paged=True
)
TIMELINE_PAGE = _item_query(
    "ThreadTimeline",
    f"timelineItems(first: 100, after: $after, {_TIMELINE_TYPES}) {{ {_TIMELINE_NODES} }}",
    paged=True,
)
EDITS_PAGE = _item_query(
    "ThreadEdits", f"userContentEdits(first: 100, after: $after) {{ {_EDIT_NODES} }}", paged=True
)
COMMENT_EDITS_PAGE = f"""
query CommentEdits($id: ID!, $after: String) {{
  node(id: $id) {{
    ... on IssueComment {{ userContentEdits(first: 100, after: $after) {{ {_EDIT_NODES} }} }}
  }}
}}
"""


@dataclass(frozen=True, slots=True)
class _Thread:
    """An item's GraphQL data with every connection read to its end. A text node is its
    GraphQL object with ``edits``: the whole edit history, ``None`` when not all of it
    could be read."""

    body: Mapping[str, Any]
    comments: Mapping[int, Mapping[str, Any]]
    """Text nodes of the comments GraphQL returned, by REST id."""
    timeline: list[Mapping[str, Any]]
    """Close, connect and disconnect events."""


def fetch_item(
    reader: IndexReader,
    repo: str,
    number: int,
    fetched_at: datetime,
    issue: Mapping[str, Any] | None = None,
) -> ItemRecord | None:
    """The item's record, ``None`` when it no longer exists. ``issue`` is its entry from
    the issues listing, saving one request; ``fetched_at`` is when that entry (or the
    item) was read, no later."""
    if issue is None:
        try:
            issue = reader.get(repo, f"/issues/{number}")
        except GitHubError as exc:
            if exc.status in (404, 410):
                return None
            raise
        if not isinstance(issue, Mapping) or issue.get("number") != number:
            return None
    timeline = read_pages(reader, repo, f"/issues/{number}/timeline")
    thread = _thread(reader, repo, number)

    updated_at = _time(issue["updated_at"])
    body = _text(issue.get("body") or "", updated_at, thread.body if thread else None)

    edited_comments = thread.comments if thread else {}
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
    events = _merge_graphql_events(events, thread.timeline if thread else [])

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


Page = Callable[[str], Mapping[str, Any] | None]
"""The connection page after a cursor; ``None`` when GraphQL did not return it."""


def _thread(reader: IndexReader, repo: str, number: int) -> _Thread | None:
    owner, name = repo.split("/", 1)
    item_variables = {"owner": owner, "name": name, "number": number}

    def query(text: str, variables: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
        """The response's data and whether it reported errors."""
        response = reader.graphql(repo, text, variables) or {}
        errors = response.get("errors")
        if errors:
            log.warning("%s#%s: GraphQL errors: %s", repo, number, errors)
        return response.get("data") or {}, bool(errors)

    def item(text: str, after: str | None = None) -> tuple[Mapping[str, Any], bool]:
        variables = item_variables if after is None else {**item_variables, "after": after}
        data, failed = query(text, variables)
        return ((data.get("repository") or {}).get("issueOrPullRequest")) or {}, failed

    def item_page(text: str, field: str) -> Page:
        return lambda after: item(text, after)[0].get(field)

    def comment_edits_page(node_id: str | None) -> Page:
        if not node_id:
            return lambda after: None
        return lambda after: (
            query(COMMENT_EDITS_PAGE, {"id": node_id, "after": after})[0].get("node") or {}
        ).get("userContentEdits")

    first, failed = item(THREAD_QUERY)
    if failed and first.get("timelineItems") is None:
        # GitHub nulls the nearest nullable parent of a field it fails to resolve: the
        # item, its repository or (at most) the connection itself.
        raise GitHubError(
            f"{repo}#{number}: GraphQL answered with errors and without the item's close "
            "and link events; the item is fetched again later"
        )
    if not first:
        return None
    timeline, complete = _all_nodes(
        first.get("timelineItems"), item_page(TIMELINE_PAGE, "timelineItems")
    )
    if not complete:
        raise GitHubError(
            f"{repo}#{number}: GraphQL did not return all close and link events; "
            "the item is fetched again later"
        )
    comments, complete = _all_nodes(first.get("comments"), item_page(COMMENTS_PAGE, "comments"))
    if not complete:
        log.warning(
            "%s#%s: GraphQL did not return all comments; texts of the missing ones are "
            "withheld for cutoffs before their last update",
            repo,
            number,
        )
    return _Thread(
        body=_text_node(first, item_page(EDITS_PAGE, "userContentEdits")),
        comments={
            node["databaseId"]: _text_node(node, comment_edits_page(node.get("id")))
            for node in comments
            if node.get("databaseId") is not None
        },
        timeline=timeline,
    )


def _all_nodes(
    connection: Mapping[str, Any] | None, next_page: Page
) -> tuple[list[Mapping[str, Any]], bool]:
    """The nodes of ``connection`` and of the pages after it, and whether all were read.
    An absent connection has no nodes."""
    nodes: list[Mapping[str, Any]] = []
    page = connection
    while page is not None:
        nodes.extend(n for n in page.get("nodes") or [] if n)
        info = page.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return nodes, True
        cursor = info.get("endCursor")
        page = next_page(cursor) if cursor else None
    return nodes, connection is None


def _text_node(node: Mapping[str, Any], next_page: Page) -> Mapping[str, Any]:
    edits, complete = _all_nodes(node.get("userContentEdits"), next_page)
    return {**node, "edits": edits if complete else None}


def _text(current: str, bound: datetime, node: Mapping[str, Any] | None) -> Text:
    """A text; ``node`` is its GraphQL text node (``_Thread``) if fetched."""
    if node is None or "lastEditedAt" not in node:
        return Text(current, bound)
    last = node.get("lastEditedAt")
    edits = node["edits"]
    revisions = (
        None
        if edits is None
        else tuple(
            sorted(
                (Revision(_time(e["editedAt"]), e.get("diff")) for e in edits if e.get("editedAt")),
                key=lambda r: r.edited_at,
            )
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


def _merge_graphql_events(events: list[Event], nodes: list[Mapping[str, Any]]) -> list[Event]:
    """Close reasons and closers from GraphQL onto the timeline's ``closed`` events, plus
    the sidebar links only GraphQL reports."""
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


class _WaitingReader:
    """``reader`` with every request that ``RateLimited`` holds back retried after the
    reset."""

    def __init__(self, reader: IndexReader, sleep: Callable[[float], None]) -> None:
        self._reader = reader
        self._sleep = sleep

    def get(self, repo: str, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return self._patiently(lambda: self._reader.get(repo, path, params))

    def graphql(
        self, repo: str, query: str, variables: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        return self._patiently(lambda: self._reader.graphql(repo, query, variables))

    def forget_installations(self) -> None:
        self._reader.forget_installations()

    def _patiently(self, request: Callable[[], Any]) -> Any:
        while True:
            try:
                return request()
            except RateLimited as exc:
                log.info("issue index reconciliation waiting: %s", exc)
                self._sleep(exc.retry_after)


class IndexSync:
    """Writes the index: single-item refreshes (webhooks) and reconciliation.

    ``reader`` decides how each repository is read; the index's query side never holds
    GitHub credentials. A refresh held back by the rate floor fails (``RateLimited``) and
    leaves its mark; reconciliation, which runs on its own thread or from the command
    line, waits for the reset with ``sleep``.
    """

    def __init__(
        self,
        store: IndexStore,
        reader: IndexReader,
        clock: Callable[[], datetime],
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.store = store
        self.reader = reader
        self._clock = clock
        self._waiting = _WaitingReader(reader, sleep)

    def mark(self, repo: str, number: int) -> None:
        """A webhook reported a change: refresh the item at the next ``refresh_marked``."""
        self.store.mark(repo, number, self._clock())

    def refresh(self, repo: str, number: int) -> bool:
        """Fetch one item again; ``False`` when it is gone (and removed from the index)."""
        return self._refresh(self.reader, repo, number)

    def _refresh(self, reader: IndexReader, repo: str, number: int) -> bool:
        started = self._clock()
        record = fetch_item(reader, repo, number, started)
        if record is None:
            self.store.delete(repo, number, started)
            return False
        self.store.put(record)
        return True

    def refresh_marked(self) -> int:
        """Refresh every marked item. An item that fails stays marked for the next call and
        the rest go on; ``RateLimited`` postpones them all."""
        marked = self.store.marked()
        for repo, number in marked:
            try:
                self.refresh(repo, number)
            except RateLimited:
                raise
            except (GitHubError, httpx.HTTPError) as exc:
                log.warning("issue index: refreshing %s#%s failed: %s", repo, number, exc)
        return len(marked)

    def _isolated(self, repo: str, number: int, fetch: Callable[[], bool]) -> bool | None:
        """``fetch()`` of one item during reconciliation; ``None`` when it fails, the item
        then marked for the next ``refresh_marked``."""
        try:
            return fetch()
        except (GitHubError, httpx.HTTPError) as exc:
            log.warning(
                "issue index: fetching %s#%s failed, marked for later: %s", repo, number, exc
            )
            self.mark(repo, number)
            return None

    def reconcile(self, repo: str, *, full: bool = False) -> SyncReport:
        """Bring ``repo`` up to date. The first reconciliation (or ``full``) walks the whole
        history; later ones re-read what changed since the previous one began."""
        reader = self._waiting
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
        listed_at = self._clock()
        for issue in read_pages(reader, repo, "/issues", params):
            number = int(issue["number"])

            def put_listed(number: int = number, issue: Mapping[str, Any] = issue) -> bool:
                # The listing entry is as old as the listing: a later refresh stays in force.
                record = fetch_item(reader, repo, number, listed_at, issue)
                if record is not None:
                    self.store.put(record)
                return record is not None

            if self._isolated(repo, number, put_listed):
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
            found = self._isolated(repo, number, lambda n=number: self._refresh(reader, repo, n))
            if found:
                fetched += 1
            elif found is False and number in known:
                removed += 1
        number, failures = top + 1, 0
        while failures < TAIL_PROBE_FAILURES:
            found = self._isolated(repo, number, lambda n=number: self._refresh(reader, repo, n))
            if found is False:
                break
            if found:
                fetched += 1
                failures = 0
            else:
                failures += 1
            number += 1
        self.store.set_synced(repo, started, complete=complete)
        return SyncReport(repo, complete, fetched, removed)
