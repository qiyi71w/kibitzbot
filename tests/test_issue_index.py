"""Issue index: the cutoff boundary of the prompt candidates and both MCP tools, edited
texts, webhook refreshes and reconciliation.

GitHub is the fake (``put_item`` gives an item its REST JSON, timeline and GraphQL object);
the index is synced through the real ``IndexSync`` and read through the run's MCP server.
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import APP_ID, DESKTOP, TARGET, Env, profile_yaml, write_config
from kibitzbot.cli import main
from kibitzbot.context import RunContext
from kibitzbot.github import APP_SOURCE, GitHubApp, GitHubError
from kibitzbot.index import sync as sync_module
from kibitzbot.index.query import IssueIndex, index_tools
from kibitzbot.index.store import IndexStore
from kibitzbot.index.sync import IndexSync
from kibitzbot.issue import Issue
from kibitzbot.phases import Phase
from kibitzbot.runtime.mcp import RESPONSE_CAP, McpServer
from kibitzbot.runtime.phase_runner import classification_prompt
from kibitzbot.service import ProjectRegistry
from kibitzbot.testing.fake_github import DEFAULT_LABELS, serve_http
from kibitzbot.testing.fake_runner import classification_verdict, succeeded
from kibitzbot.testing.profiles import lizzieyzy_next_test_profile
from kibitzbot.testing.webhooks import installation, installation_repositories, issue_opened

CUTOFF = "2026-03-10T00:00:00Z"
AS_OF = datetime(2026, 3, 10, tzinfo=UTC)
LEAKS = (
    "zebrafix",
    "zebrabody",
    "zebraedit",
    "leakcomment",
    "fixed-in-release",
    "completed",
    "abc123",
)
"""Words that only appear in what happened after the cutoff."""


# GitHub shapes --------------------------------------------------------------------------


def _user(login: str) -> dict[str, Any]:
    return {"login": login, "type": "User"}


def _issue(
    number: int,
    title: str,
    body: str,
    created: str,
    updated: str,
    *,
    state: str = "open",
    state_reason: str | None = None,
    labels: tuple[str, ...] = (),
    merged_at: str | None = None,
    pull_request: bool = False,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "state_reason": state_reason,
        "user": _user("reporter"),
        "author_association": "NONE",
        "created_at": created,
        "updated_at": updated,
        "closed_at": updated if state == "closed" else None,
        "labels": [{"name": label} for label in labels],
    }
    if pull_request:
        data["pull_request"] = {"merged_at": merged_at}
    return data


def _commented(
    comment_id: int, body: str, created: str, updated: str | None = None
) -> dict[str, Any]:
    return {
        "event": "commented",
        "id": comment_id,
        "user": _user("helper"),
        "author_association": "NONE",
        "body": body,
        "created_at": created,
        "updated_at": updated or created,
    }


def _event(kind: str, at: str, **extra: Any) -> dict[str, Any]:
    return {"event": kind, "created_at": at, **extra}


def _edits(*revisions: tuple[str, str]) -> dict[str, Any]:
    """GraphQL edit history; ``revisions`` oldest first, served newest first like GitHub."""
    nodes = [{"editedAt": at, "diff": text} for at, text in reversed(revisions)]
    return {"pageInfo": {"hasNextPage": False}, "nodes": nodes}


def _node(body: str, *revisions: tuple[str, str]) -> dict[str, Any]:
    return {
        "body": body,
        "lastEditedAt": revisions[-1][0] if len(revisions) > 1 else None,
        "userContentEdits": _edits(*revisions) if len(revisions) > 1 else _edits(),
    }


ORIGINAL_BODY = "Loading an SGF with comments crashes the loader."


def seed(env: Env) -> None:
    """A thread filed before the cutoff that changes in every way after it, the Replay
    target filed at the cutoff, and a fix and a repeat filed after it."""
    gh = env.github
    five_body = "Loading an SGF with comments crashes. UPDATE zebrabody: fixed in 1.2"
    gh.put_item(
        TARGET,
        _issue(
            5,
            "SGF loader crash zebrafix",
            five_body,
            "2026-03-01T00:00:00Z",
            "2026-03-21T00:00:00Z",
            state="closed",
            state_reason="completed",
            labels=("bug", "fixed-in-release"),
        ),
        [
            _event("labeled", "2026-03-01T00:00:01Z", label={"name": "bug"}),
            _event("labeled", "2026-03-02T00:00:00Z", label={"name": "needs-triage"}),
            _commented(501, "I can reproduce with sample.sgf", "2026-03-03T00:00:00Z"),
            _commented(
                502,
                "Looking into it. zebraedit later",
                "2026-03-04T00:00:00Z",
                "2026-03-20T00:00:00Z",
            ),
            _commented(
                503, "Same here leakcomment", "2026-03-05T00:00:00Z", "2026-03-21T00:00:00Z"
            ),
            _event(
                "renamed",
                "2026-03-12T00:00:00Z",
                rename={
                    "from": "SGF loader crash with comments",
                    "to": "SGF loader crash zebrafix",
                },
            ),
            _event(
                "cross-referenced",
                "2026-03-13T00:00:00Z",
                source={
                    "issue": {
                        "number": 21,
                        "repository": {"full_name": TARGET},
                        "pull_request": {"merged_at": "2026-03-14T00:00:00Z"},
                        "closed_at": "2026-03-14T00:00:00Z",
                    }
                },
            ),
            _event("unlabeled", "2026-03-14T00:00:01Z", label={"name": "needs-triage"}),
            _event("labeled", "2026-03-14T00:00:02Z", label={"name": "fixed-in-release"}),
            _event("referenced", "2026-03-14T00:00:00Z", commit_id="abc123"),
            _event("closed", "2026-03-14T00:00:03Z", commit_id="abc123"),
            _commented(504, "Fixed by #21 leakcomment", "2026-03-15T00:00:00Z"),
        ],
        {
            **_node(
                five_body,
                ("2026-03-01T00:00:00Z", ORIGINAL_BODY),
                ("2026-03-15T00:00:00Z", five_body),
            ),
            "comments": {
                "nodes": [
                    {"databaseId": 501, **_node("I can reproduce with sample.sgf")},
                    {
                        "databaseId": 502,
                        **_node(
                            "Looking into it. zebraedit later",
                            ("2026-03-04T00:00:00Z", "Looking into it."),
                            ("2026-03-20T00:00:00Z", "Looking into it. zebraedit later"),
                        ),
                    },
                    # 503: GraphQL has no edit history for it.
                    {"databaseId": 504, **_node("Fixed by #21 leakcomment")},
                ]
            },
            "timelineItems": {
                "nodes": [
                    {
                        "__typename": "ClosedEvent",
                        "createdAt": "2026-03-14T00:00:03Z",
                        "stateReason": "COMPLETED",
                        "closer": {
                            "__typename": "PullRequest",
                            "number": 21,
                            "repository": {"nameWithOwner": TARGET},
                            "mergedAt": "2026-03-14T00:00:00Z",
                            "closedAt": "2026-03-14T00:00:00Z",
                        },
                    }
                ]
            },
        },
    )
    # No GraphQL data at all: its body may have been edited after the cutoff.
    gh.put_item(
        TARGET,
        _issue(
            6,
            "Board flickers on resize",
            "zebrabody flicker",
            "2026-03-02T00:00:00Z",
            "2026-03-25T00:00:00Z",
        ),
    )
    target_body = "Opening an SGF file that has comments crashes. zebrabody"
    gh.put_item(
        TARGET,
        _issue(
            20, "SGF with comments crashes the loader", target_body, CUTOFF, "2026-03-18T00:00:00Z"
        ),
        [],
        _node(
            target_body,
            (CUTOFF, "Opening an SGF file that has comments crashes."),
            ("2026-03-11T00:00:00Z", target_body),
        ),
    )
    gh.put_item(
        TARGET,
        _issue(
            21,
            "Fix SGF comment crash zebrafix",
            "Fixes #5",
            "2026-03-13T00:00:00Z",
            "2026-03-14T00:00:00Z",
            state="closed",
            merged_at="2026-03-14T00:00:00Z",
            pull_request=True,
        ),
        [_event("merged", "2026-03-14T00:00:00Z", commit_id="abc123")],
        _node("Fixes #5"),
    )
    gh.put_item(
        TARGET,
        _issue(
            22,
            "SGF comments crash again",
            "sgf crash comments loader",
            "2026-03-16T00:00:00Z",
            "2026-03-16T00:00:00Z",
        ),
    )


@pytest.fixture
def index(env: Env) -> tuple[IndexSync, IssueIndex]:
    seed(env)
    store = IndexStore(env.db)
    reader = GitHubApp(APP_ID, env.private_key, transport=env.github.transport())
    sync = IndexSync(store, reader, env.clock)
    sync.reconcile(TARGET)
    return sync, IssueIndex(store)


def _replay() -> RunContext:
    return RunContext.replay(TARGET, "c0ffee", AS_OF, Path("/nonexistent"))


TARGET_ISSUE = Issue(
    20,
    "SGF with comments crashes the loader",
    "Opening an SGF file that has comments crashes.",
    "reporter",
    AS_OF,
)


class Tools:
    """The run's MCP server with the index tools of a Replay cut off at ``AS_OF``."""

    def __init__(self, index: IssueIndex, tmp: Path) -> None:
        self.server = McpServer(
            run_id="r",
            token="t",  # noqa: S106 - synthetic
            socket_path=tmp / "mcp.sock",
            journal=tmp / "mcp.jsonl",
            tools=_tools(index),
        )

    def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        reply = self.server.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert reply is not None
        return reply["result"]

    def json(self, name: str, **arguments: Any) -> dict[str, Any]:
        """A successful reply, which must fit the server's cap without being cut."""
        result = self.call(name, **arguments)
        assert result["isError"] is False
        text = result["content"][0]["text"]
        structured = json.dumps(result.get("structuredContent", ""), ensure_ascii=False)
        assert len(text.encode()) + len(structured.encode()) <= RESPONSE_CAP
        return json.loads(text)  # a reply the server had to cut is no longer JSON

    def thread(self, number: int) -> dict[str, Any]:
        """Every page of a thread, put back together: header fields, ``body`` and
        ``comments`` (``None`` bodies are withheld)."""
        first = self.json("fetch_issue_thread", number=number)
        pages = [first] + [
            self.json("fetch_issue_thread", number=number, page=n)
            for n in range(2, first["pages"] + 1)
        ]
        entries = [e for p in pages for e in p["entries"]]
        body = [e for e in entries if e["part"] == "body"]
        comments: dict[int, dict[str, Any]] = {}
        for e in entries:
            if e["part"] == "comment":
                comment = comments.setdefault(
                    e["comment"], {k: e[k] for k in ("author", "created_at")} | {"body": ""}
                )
                if "withheld" in e:
                    comment["body"] = None
                else:
                    comment["body"] += e["text"]
        return {
            **first["header"],
            "pages": pages,
            "body": None if "withheld" in body[0] else "".join(e["text"] for e in body),
            "comments": list(comments.values()),
        }


def _tools(index: IssueIndex) -> list[Any]:
    return index_tools(index.cut(TARGET, AS_OF))


def _no_leak(text: str) -> None:
    lowered = text.casefold()
    for word in LEAKS:
        assert word not in lowered, word


# Prompt candidates --------------------------------------------------------------------------


def test_prompt_candidates_show_only_the_thread_as_it_stood_at_the_cutoff(index) -> None:
    _, issue_index = index

    prompt = classification_prompt(
        _replay(),
        TARGET_ISSUE,
        lizzieyzy_next_test_profile(),
        issue_index.duplicate_candidates(_replay(), TARGET_ISSUE),
    )

    candidates = prompt.split("Closest matches", 1)[1].split("Project notes", 1)[0]
    assert "#5 [issue, open] SGF loader crash with comments" in candidates
    assert "labels: bug, needs-triage" in candidates
    assert ORIGINAL_BODY in candidates
    for absent in ("#20", "#21", "#22", "closed", "merged"):
        assert absent not in candidates
    _no_leak(candidates)


# MCP tools ----------------------------------------------------------------------------------


def test_search_issues_matches_and_shows_only_text_from_before_the_cutoff(index, tmp_path) -> None:
    _, issue_index = index
    tools = Tools(issue_index, tmp_path)

    result = tools.call("search_issues", query="SGF comments crash loader zebrafix leakcomment")
    found = json.loads(result["content"][0]["text"])["results"]

    assert {r["number"] for r in found} == {5, 20}
    [five] = [r for r in found if r["number"] == 5]
    assert five["title"] == "SGF loader crash with comments"
    assert (five["state"], five["state_reason"], five["labels"]) == (
        "open",
        None,
        ["bug", "needs-triage"],
    )
    _no_leak(json.dumps(result))
    for word in ("zebrafix", "zebrabody", "zebraedit", "leakcomment", "abc123"):
        assert tools.json("search_issues", query=word)["results"] == []


def test_fetch_issue_thread_rebuilds_the_thread_at_the_cutoff(index, tmp_path) -> None:
    _, issue_index = index
    tools = Tools(issue_index, tmp_path)

    thread = tools.thread(5)

    assert thread["title"] == "SGF loader crash with comments"
    assert (thread["state"], thread["state_reason"], thread["closed_at"]) == ("open", None, None)
    assert thread["labels"] == ["bug", "needs-triage"]
    assert thread["body"] == ORIGINAL_BODY
    comments = {c["created_at"]: c for c in thread["comments"]}
    assert list(comments) == [
        "2026-03-03T00:00:00Z",
        "2026-03-04T00:00:00Z",
        "2026-03-05T00:00:00Z",
    ]
    assert comments["2026-03-03T00:00:00Z"]["body"] == "I can reproduce with sample.sgf"
    # Edited after the cutoff: rebuilt from the edit history ...
    assert comments["2026-03-04T00:00:00Z"]["body"] == "Looking into it."
    # ... or withheld without one; never the current text.
    assert comments["2026-03-05T00:00:00Z"]["body"] is None
    assert thread["linked_pull_requests"] == []
    assert (thread["closed_by_commit"], thread["referencing_commits"]) == (None, [])
    _no_leak(json.dumps(thread))


def test_a_body_that_may_have_changed_without_history_is_withheld(index, tmp_path) -> None:
    _, issue_index = index
    tools = Tools(issue_index, tmp_path)

    thread = tools.thread(6)

    assert thread["title"] == "Board flickers on resize"
    assert thread["body"] is None
    assert "withheld" in thread["pages"][0]["entries"][0]
    _no_leak(json.dumps(thread))


def test_the_replay_target_itself_is_rebuilt_as_filed(index, tmp_path) -> None:
    _, issue_index = index

    view = issue_index.view(TARGET, 20, AS_OF)

    assert view is not None
    assert view.body == "Opening an SGF file that has comments crashes."
    assert view.comments == ()


@pytest.mark.parametrize("number", [21, 22, 999])
def test_items_after_the_cutoff_look_exactly_like_missing_ones(index, tmp_path, number) -> None:
    _, issue_index = index
    tools = Tools(issue_index, tmp_path)

    result = tools.call("fetch_issue_thread", number=number)

    assert result["isError"] is True
    assert result["content"][0]["text"] == f"#{number} is not in the issue index for this run"


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search_issues", {"query": "sgf", "as_of": "2026-12-01T00:00:00Z"}),
        ("search_issues", {"query": "sgf", "created_before": "2026-12-01"}),
        ("fetch_issue_thread", {"number": 21, "as_of": None}),
    ],
)
def test_the_agent_cannot_move_the_cutoff(index, tmp_path, name, arguments) -> None:
    _, issue_index = index
    tools = Tools(issue_index, tmp_path)

    result = tools.call(name, **arguments)

    assert result["isError"] is True
    assert "cannot be changed" in result["content"][0]["text"]


def test_without_a_cutoff_the_index_shows_the_fix_links(index) -> None:
    _, issue_index = index

    five = issue_index.view(TARGET, 5, None)
    fix = issue_index.view(TARGET, 21, None)

    assert five is not None
    assert fix is not None
    assert (five.state, five.state_reason, five.closed_by_commit) == (
        "closed",
        "completed",
        "abc123",
    )
    assert {(p.number, p.via, p.state) for p in five.linked_pull_requests} == {
        (21, "closed", "merged")
    }
    assert (fix.is_pull_request, fix.merge_commit) == (True, "abc123")


# Keeping the index current ------------------------------------------------------------------


def test_a_webhook_refreshes_the_item_it_touched(env: Env, index) -> None:
    sync, issue_index = index
    env.orchestrator.index = sync
    issue = _issue(
        30,
        "Engine path ignored",
        "The engine path setting is ignored.",
        "2026-04-01T00:00:00Z",
        "2026-04-01T00:00:00Z",
    )
    env.github.put_item(TARGET, issue)
    # Filed by a Maintainer: not triaged, but still indexed.
    opened = issue_opened(
        TARGET, 30, "reporter", association="OWNER", title=issue["title"], body=issue["body"]
    )
    env.deliver("issues", opened)
    env.step()
    assert issue_index.view(TARGET, 30, None) is not None

    env.github.put_item(
        TARGET,
        {**issue, "updated_at": "2026-04-02T00:00:00Z", "labels": [{"name": "bug"}]},
        [_event("labeled", "2026-04-02T00:00:00Z", label={"name": "bug"})],
    )
    env.deliver("issues", {**opened, "action": "labeled"})
    env.step()

    view = issue_index.view(TARGET, 30, None)
    assert view is not None
    assert view.labels == ("bug",)
    assert sync.store.marked() == []


def test_reconciliation_catches_up_without_webhooks(env: Env, index) -> None:
    sync, issue_index = index
    gh = env.github
    env.clock.advance(timedelta(hours=1))
    changed = "2026-12-01T12:30:00Z"
    gh.put_item(
        TARGET,
        _issue(
            22,
            "SGF comments crash again (renamed)",
            "x",
            "2026-03-16T00:00:00Z",
            changed,
        ),
    )
    gh.put_item(TARGET, _issue(23, "New issue", "y", changed, changed))
    gh.put_item(
        TARGET,
        _issue(
            24,
            "New pull request",
            "z",
            changed,
            changed,
            pull_request=True,
        ),
    )
    gh.put_item(
        TARGET,
        _issue(
            25,
            "Newest pull request",
            "z",
            changed,
            changed,
            pull_request=True,
        ),
    )
    gh.delete_item(TARGET, 6)

    incremental = sync.reconcile(TARGET)
    renamed = issue_index.view(TARGET, 22, None)
    assert not incremental.complete
    assert renamed is not None
    assert renamed.title.endswith("(renamed)")
    assert {n for n in (23, 24, 25) if issue_index.view(TARGET, n, None)} == {23, 24, 25}

    full = sync.reconcile(TARGET, full=True)
    assert full.complete
    assert full.removed == 1
    assert issue_index.view(TARGET, 6, None) is None


def test_a_failed_refresh_keeps_the_mark(env: Env, index) -> None:
    sync, _ = index
    sync.mark(TARGET, 5)
    env.github.repos[TARGET.casefold()].installation_id = 99  # tokens no longer cover it

    env.orchestrator.index = sync
    env.step()

    assert sync.store.marked() == [(TARGET, 5)]


def _closed_long_ago_thread(env: Env) -> None:
    """Item 80: everything that decides its state at the cutoff sits on a second GraphQL
    page (two nodes per page): the oldest body revisions, the third comment and its
    original text, the sidebar link and the close reason."""
    env.github.graphql_page_size = 2
    body_revisions = (
        ("2026-02-01T00:00:00Z", "Board freezes when loading a kifu."),
        ("2026-03-05T00:00:00Z", "Board freezes when loading a kifu with variations."),
        ("2026-03-12T00:00:00Z", "zebrabody: fixed upstream"),
        ("2026-03-15T00:00:00Z", "zebrabody: fixed upstream, see release"),
    )
    comment_revisions = (
        ("2026-03-06T00:00:00Z", "Workaround: strip the variations first."),
        ("2026-03-12T00:00:00Z", "Workaround: strip the variations. leakcomment"),
        ("2026-03-15T00:00:00Z", "Workaround: strip the variations. leakcomment v2"),
    )
    comments = [
        _commented(801, "Same on my machine.", "2026-03-02T00:00:00Z"),
        _commented(802, "Does 1.1 do it too?", "2026-03-03T00:00:00Z"),
        _commented(803, comment_revisions[-1][1], "2026-03-06T00:00:00Z", "2026-03-15T00:00:00Z"),
    ]

    def pull_request(number: int) -> dict[str, Any]:
        return {
            "number": number,
            "repository": {"nameWithOwner": TARGET},
            "mergedAt": None,
            "closedAt": None,
        }

    env.github.put_item(
        TARGET,
        _issue(
            80,
            "Freeze on kifu load",
            body_revisions[-1][1],
            "2026-02-01T00:00:00Z",
            "2026-03-20T00:00:00Z",
        ),
        [
            *comments[:2],
            _event("closed", "2026-03-05T00:00:00Z", commit_id="def456"),
            comments[2],
            _event("reopened", "2026-03-12T00:00:00Z"),
        ],
        {
            **_node(body_revisions[-1][1], *body_revisions),
            "comments": {
                "nodes": [
                    {"databaseId": 801, **_node("Same on my machine.")},
                    {"databaseId": 802, **_node("Does 1.1 do it too?")},
                    {"databaseId": 803, **_node(comment_revisions[-1][1], *comment_revisions)},
                ]
            },
            "timelineItems": {
                "nodes": [
                    {
                        "__typename": "ConnectedEvent",
                        "createdAt": "2026-03-02T00:00:00Z",
                        "subject": pull_request(81),
                    },
                    {
                        "__typename": "DisconnectedEvent",
                        "createdAt": "2026-03-03T00:00:00Z",
                        "subject": pull_request(81),
                    },
                    {
                        "__typename": "ConnectedEvent",
                        "createdAt": "2026-03-04T00:00:00Z",
                        "subject": pull_request(82),
                    },
                    {
                        "__typename": "ClosedEvent",
                        "createdAt": "2026-03-05T00:00:00Z",
                        "stateReason": "NOT_PLANNED",
                        "closer": {"__typename": "Commit", "oid": "def456"},
                    },
                ]
            },
        },
    )


def test_history_on_later_graphql_pages_is_read_at_the_cutoff(env: Env, index) -> None:
    sync, issue_index = index
    _closed_long_ago_thread(env)

    sync.refresh(TARGET, 80)
    view = issue_index.view(TARGET, 80, AS_OF)

    assert view is not None
    assert view.body == "Board freezes when loading a kifu with variations."
    assert [c.body for c in view.comments] == [
        "Same on my machine.",
        "Does 1.1 do it too?",
        "Workaround: strip the variations first.",
    ]
    assert (view.state, view.state_reason, view.closed_by_commit) == (
        "closed",
        "not_planned",
        "def456",
    )
    assert [(p.number, p.via) for p in view.linked_pull_requests] == [(82, "connected")]


def test_history_graphql_cannot_page_through_is_withheld_or_not_indexed(env: Env, index) -> None:
    sync, issue_index = index
    _closed_long_ago_thread(env)

    env.github.graphql_unavailable = {"CommentEdits"}
    sync.refresh(TARGET, 80)
    view = issue_index.view(TARGET, 80, AS_OF)
    assert view is not None
    assert view.body == "Board freezes when loading a kifu with variations."
    assert [c.body for c in view.comments] == ["Same on my machine.", "Does 1.1 do it too?", None]

    # Close reasons and links have no withheld form: the item is not indexed without them.
    sync.store.delete(TARGET, 80, env.clock())
    env.github.graphql_unavailable = {"ThreadTimeline"}
    with pytest.raises(GitHubError):
        sync.refresh(TARGET, 80)
    assert issue_index.view(TARGET, 80, None) is None


@pytest.mark.parametrize(
    "failure",
    [
        {"graphql_unavailable": {"Thread"}},
        {"graphql_nulled": {"Thread": "repository"}},
        {"graphql_nulled": {"Thread": "issueOrPullRequest"}},
        {"graphql_nulled": {"Thread": "timelineItems"}},
    ],
    ids=["no-data", "repository-nulled", "item-nulled", "timeline-nulled"],
)
def test_a_failed_first_thread_query_keeps_the_stored_item_and_its_mark(
    env: Env, index, failure: dict[str, Any]
) -> None:
    sync, issue_index = index
    _closed_long_ago_thread(env)
    sync.refresh(TARGET, 80)

    env.clock.advance(timedelta(minutes=1))
    sync.mark(TARGET, 80)
    for name, value in failure.items():
        setattr(env.github, name, value)
    sync.refresh_marked()

    view = issue_index.view(TARGET, 80, AS_OF)
    assert view is not None
    assert view.state_reason == "not_planned"
    assert [(p.number, p.via) for p in view.linked_pull_requests] == [(82, "connected")]
    assert sync.store.marked() == [(TARGET, 80)]

    env.github.graphql_unavailable = set()
    env.github.graphql_nulled = {}
    env.clock.advance(timedelta(minutes=1))
    sync.refresh_marked()
    assert sync.store.marked() == []


def _renamed_after_failing_item(env: Env, sync: IndexSync) -> None:
    """Item 80 cannot be read to its end (its later timeline page keeps failing) and is
    marked before item 22, which was renamed."""
    _closed_long_ago_thread(env)
    env.github.graphql_unavailable = {"ThreadTimeline"}
    env.clock.advance(timedelta(hours=1))
    sync.mark(TARGET, 80)
    env.clock.advance(timedelta(minutes=1))
    env.github.put_item(
        TARGET, _issue(22, "Renamed", "x", "2026-03-16T00:00:00Z", "2026-12-01T12:30:00Z")
    )
    sync.mark(TARGET, 22)


def test_an_item_that_keeps_failing_does_not_hold_up_the_other_refreshes(env: Env, index) -> None:
    sync, issue_index = index
    _renamed_after_failing_item(env, sync)

    sync.refresh_marked()

    assert issue_index.view(TARGET, 80, None) is None
    renamed = issue_index.view(TARGET, 22, None)
    assert renamed is not None
    assert renamed.title == "Renamed"
    assert sync.store.marked() == [(TARGET, 80)]


def test_an_item_that_keeps_failing_does_not_stop_reconciliation(env: Env, index) -> None:
    sync, issue_index = index
    _renamed_after_failing_item(env, sync)

    sync.reconcile(TARGET, full=True)

    assert issue_index.view(TARGET, 80, None) is None
    renamed = issue_index.view(TARGET, 22, None)
    assert renamed is not None
    assert renamed.title == "Renamed"
    assert sync.store.marked() == [(TARGET, 80)]


def _tail_pull_requests(env: Env) -> None:
    """Past the listing's last number (22): pull request 23, whose later timeline page
    keeps failing, and pull request 24; 25 does not exist."""
    env.github.graphql_page_size = 2
    changed = "2026-12-01T12:30:00Z"
    links = [
        {
            "__typename": "ConnectedEvent",
            "createdAt": changed,
            "subject": {
                "number": n,
                "repository": {"nameWithOwner": TARGET},
                "mergedAt": None,
                "closedAt": None,
            },
        }
        for n in (5, 6, 20)
    ]
    env.github.put_item(
        TARGET,
        _issue(23, "Failing pull request", "a", changed, changed, pull_request=True),
        [],
        {**_node("a"), "timelineItems": {"nodes": links}},
    )
    env.github.put_item(
        TARGET,
        _issue(24, "Healthy pull request", "b", changed, changed, pull_request=True),
        [],
        _node("b"),
    )
    env.github.graphql_unavailable = {"ThreadTimeline"}


def test_a_failing_tail_pull_request_does_not_hide_the_next_one(env: Env, index) -> None:
    sync, issue_index = index
    _tail_pull_requests(env)
    env.clock.advance(timedelta(hours=1))
    env.github.requests.clear()

    sync.reconcile(TARGET)

    assert issue_index.view(TARGET, 23, None) is None
    healthy = issue_index.view(TARGET, 24, None)
    assert healthy is not None
    assert healthy.title == "Healthy pull request"
    assert sync.store.marked() == [(TARGET, 23)]
    probed = [p for m, p in env.github.requests if m == "GET" and p.count("/") == 5]
    assert probed[-1] == f"/repos/{TARGET}/issues/25"  # gone: probing stops there


class _OfflineReader:
    """The network drops right after the issues listing: every single-item read fails."""

    def __init__(self, reader: GitHubApp) -> None:
        self._reader = reader
        self.attempts: list[int] = []

    def get(self, repo: str, path: str, params: Any = None) -> Any:
        if m := re.fullmatch(r"/issues/(\d+)", path):
            self.attempts.append(int(m.group(1)))
            raise httpx.ConnectError("network is unreachable")
        return self._reader.get(repo, path, params)

    def graphql(self, repo: str, query: str, variables: Any) -> Any:
        return self._reader.graphql(repo, query, variables)


def test_tail_probing_stops_after_a_bounded_run_of_failures(env: Env, index) -> None:
    sync, _ = index
    env.clock.advance(timedelta(hours=1))
    reader = _OfflineReader(sync.reader)

    IndexSync(sync.store, reader, env.clock).reconcile(TARGET)

    limit = sync_module.TAIL_PROBE_FAILURES
    assert reader.attempts == list(range(23, 23 + limit))
    assert sync.store.marked() == [(TARGET, n) for n in reader.attempts]


class _InterleavedReader:
    """Runs ``meanwhile`` just before the first read of ``path``, then reads on."""

    def __init__(self, reader: GitHubApp, path: str, meanwhile: Any) -> None:
        self._reader = reader
        self._path = path
        self._meanwhile = meanwhile

    def get(self, repo: str, path: str, params: Any = None) -> Any:
        if path == self._path and self._meanwhile is not None:
            meanwhile, self._meanwhile = self._meanwhile, None
            meanwhile()
        return self._reader.get(repo, path, params)

    def graphql(self, repo: str, query: str, variables: Any) -> Any:
        return self._reader.graphql(repo, query, variables)


def test_reconciliation_does_not_overwrite_a_newer_webhook_refresh(env: Env, index) -> None:
    sync, issue_index = index
    env.clock.advance(timedelta(hours=1))
    renamed = _issue(22, "Renamed once", "x", "2026-03-16T00:00:00Z", "2026-12-01T12:30:00Z")
    env.github.put_item(TARGET, renamed)

    def webhook_refresh() -> None:
        # After reconciliation listed the issues: renamed again, refreshed by its webhook.
        env.clock.advance(timedelta(minutes=1))
        env.github.put_item(
            TARGET, {**renamed, "title": "Renamed twice", "updated_at": "2026-12-01T13:01:00Z"}
        )
        sync.refresh(TARGET, 22)

    reader = _InterleavedReader(sync.reader, "/issues/22/timeline", webhook_refresh)
    IndexSync(sync.store, reader, env.clock).reconcile(TARGET)

    view = issue_index.view(TARGET, 22, None)
    assert view is not None
    assert view.title == "Renamed twice"


# Reading repositories without the App -------------------------------------------------------

PUBLIC = "example/public-project"


def _public_repo(env: Env) -> None:
    repo = env.github.add_repo(PUBLIC, None, public=True, labels=(*DEFAULT_LABELS, "needs-info"))
    env.github.put_item(
        PUBLIC, _issue(1, "Public issue", "text", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z")
    )
    assert repo.installation_id is None


def test_the_index_reads_a_repository_without_the_app_only_through_the_configured_installation(
    env: Env, capsys
) -> None:
    _public_repo(env)
    with serve_http(env.github) as url:
        assert main(["--config", str(write_config(env, url)), "index", "sync", PUBLIC]) == 1
        assert "public_read_installation" in capsys.readouterr().err

        config = str(write_config(env, url, public_read_installation=1))
        assert main(["--config", config, "index", "sync", PUBLIC]) == 0
        assert main(["--config", config, "index", "show", f"{PUBLIC}#1"]) == 0
    assert '"title":"Public issue"' in capsys.readouterr().out
    assert not [w for w in env.github.writes if w.path.startswith(f"/repos/{PUBLIC}")]
    assert env.github.revoked == [1]  # the token of the successful sync, revoked after use


def test_the_service_checks_labels_of_a_repository_without_the_app_the_same_way(
    env: Env,
) -> None:
    _public_repo(env)
    (env.profiles / "public.yaml").write_text(profile_yaml(PUBLIC))

    unconfigured = ProjectRegistry(
        env.profiles, GitHubApp(APP_ID, env.private_key, transport=env.github.transport())
    )
    profile, problem = unconfigured.active(PUBLIC)
    assert profile is None
    assert problem is not None
    assert "public_read_installation" in problem

    app = GitHubApp(
        APP_ID, env.private_key, transport=env.github.transport(), public_read_installation=1
    )
    profile, problem = ProjectRegistry(env.profiles, app).active(PUBLIC)
    assert problem is None
    assert profile is not None
    assert profile.repo == PUBLIC
    assert app.issue(PUBLIC, 1).issue.title == "Public issue"
    with pytest.raises(GitHubError, match="read-only"):
        app.add_labels(PUBLIC, 1, ["bug"])
    assert env.github.writes == []


def test_installation_changes_switch_the_identity_without_a_restart(env: Env) -> None:
    _public_repo(env)
    orchestrator = env.start(public_read_installation=1)
    live = env.app
    reader = GitHubApp(
        APP_ID,
        env.private_key,
        transport=env.github.transport(),
        installation_lookup=env.store.installation_for,
        public_read_installation=1,
    )
    orchestrator.index = IndexSync(IndexStore(env.db), reader, env.clock)
    fake = env.github.repos[PUBLIC.casefold()]

    def read_through_the_app() -> bool:
        sources = {client.read_source(PUBLIC) for client in (live, reader)}
        assert len(sources) == 1
        return sources == {APP_SOURCE}

    assert not read_through_the_app()
    assert live.installation_token(PUBLIC) is None

    repositories = "installation_repositories"
    for added, removed in (
        (
            (repositories, installation_repositories(77, "example", added=[PUBLIC], removed=[])),
            (repositories, installation_repositories(77, "example", added=[], removed=[PUBLIC])),
        ),
        (
            ("installation", installation("created", 77, "example", [PUBLIC])),
            ("installation", installation("deleted", 77, "example", [])),
        ),
    ):
        fake.installation_id = 77
        env.deliver(*added)
        env.step()

        assert read_through_the_app()
        assert live.installation_token(PUBLIC) is not None
        live.add_labels(PUBLIC, 1, ["bug"])

        fake.installation_id = None
        env.deliver(*removed)
        env.step()

        assert not read_through_the_app()
        assert live.installation_token(PUBLIC) is None
        with pytest.raises(GitHubError, match="read-only"):
            live.add_labels(PUBLIC, 1, ["bug"])
    assert [w.method for w in env.github.writes_to(PUBLIC)] == ["POST", "POST"]


# Reply size ---------------------------------------------------------------------------------


def test_a_long_thread_is_read_page_by_page_without_losing_text(env: Env, index, tmp_path) -> None:
    sync, issue_index = index
    body = "".join(f"line {n}: the board shows stone {n} in the wrong place.\n" for n in range(150))
    comments = [
        _commented(
            900 + n,
            f"comment {n} " + "跟进说明 " * (60 + n * 7),
            f"2026-03-0{1 + n % 8}T0{n % 10}:00:00Z",
        )
        for n in range(30)
    ]
    comments.sort(key=lambda c: (c["created_at"], c["id"]))
    env.github.put_item(
        TARGET,
        _issue(40, "Long thread", body, "2026-02-01T00:00:00Z", "2026-02-01T00:00:00Z"),
        comments,
        {
            **_node(body),
            "comments": {"nodes": [{"databaseId": c["id"], **_node(c["body"])} for c in comments]},
        },
    )
    sync.refresh(TARGET, 40)
    tools = Tools(issue_index, tmp_path)

    thread = tools.thread(40)

    pages = thread["pages"]
    assert len(pages) > 3
    assert [p["page"] for p in pages] == list(range(1, len(pages) + 1))
    assert all(
        p["next"] == f"call fetch_issue_thread with number=40 and page={p['page'] + 1}"
        for p in pages[:-1]
    )
    assert pages[-1]["next"] is None
    assert pages[-1]["comments_after_this_page"] == 0
    assert pages[0]["comments_after_this_page"] == 30
    assert [p["comments_after_this_page"] for p in pages] == sorted(
        (p["comments_after_this_page"] for p in pages), reverse=True
    )
    assert thread["body"] == body
    assert [c["body"] for c in thread["comments"]] == [c["body"] for c in comments]
    assert tools.call("fetch_issue_thread", number=40, page=len(pages) + 1)["isError"] is True


def test_prompt_candidates_stay_within_the_budget(env: Env, index) -> None:
    sync, issue_index = index
    for n in range(50, 60):
        env.github.put_item(
            TARGET,
            _issue(
                n,
                "SGF 棋谱崩溃 " * 40,
                "打开带评论的 SGF 时加载器崩溃 " * 200,
                "2026-03-01T00:00:00Z",
                "2026-03-01T00:00:00Z",
            ),
            [],
            _node("打开带评论的 SGF 时加载器崩溃 " * 200),
        )
        sync.refresh(TARGET, n)

    text = issue_index.duplicate_candidates(_replay(), TARGET_ISSUE)

    assert len(text.encode()) <= RESPONSE_CAP
    assert text.count("\n- #") + text.startswith("- #") == 5


def test_a_header_with_long_lists_shows_fewer_items_instead_of_overflowing(env: Env, index) -> None:
    sync, issue_index = index
    labels = tuple(f"标签{n} " + "很长的分类名称" * 12 for n in range(20))
    env.github.put_item(
        TARGET,
        _issue(
            70,
            "标题" * 200,
            "正文",
            "2026-03-01T00:00:00Z",
            "2026-03-01T00:00:00Z",
            labels=labels,
        ),
        [],
        _node("正文"),
    )
    sync.refresh(TARGET, 70)
    fetch = {t.name: t for t in index_tools(issue_index.cut(TARGET, None))}["fetch_issue_thread"]

    reply = fetch.call({"number": 70})

    assert len(reply.text.encode()) <= RESPONSE_CAP
    header = json.loads(reply.text)["header"]
    assert len(header["labels"]) + header["labels_not_shown"] == len(labels)


class _FakeTime:
    """Epoch seconds that move only when something sleeps."""

    def __init__(self) -> None:
        self.now = float(int(time.time()))
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


def test_reconciliation_waits_while_a_rate_limit_budget_is_below_the_floor(env: Env) -> None:
    seed(env)
    clock = _FakeTime()
    env.github.rate_clock = clock
    env.github.rate_remaining = {"core": 1004, "graphql": 5000}
    reader = GitHubApp(
        APP_ID, env.private_key, transport=env.github.transport(), rate_floor=1000, rate_clock=clock
    )

    IndexSync(IndexStore(env.db), reader, env.clock, sleep=clock.sleep).reconcile(TARGET)

    core_requests = reader.requests["core"]
    assert core_requests > 6
    # The fifth core reply fell below 1000; every core request after it waited for a reset.
    assert clock.waits == [65] * (core_requests - 5)
    assert reader.requests["graphql"] == 5


def test_a_low_index_budget_postpones_webhook_refreshes_without_holding_up_runs(
    env: Env, index
) -> None:
    sync, issue_index = index
    env.start([(Phase.CLASSIFICATION, succeeded(classification_verdict(needs_reproduction=False)))])
    clock = _FakeTime()
    env.github.rate_clock = clock
    reader = GitHubApp(
        APP_ID, env.private_key, transport=env.github.transport(), rate_floor=1000, rate_clock=clock
    )
    refreshes = IndexSync(sync.store, reader, env.clock, sleep=clock.sleep)
    env.orchestrator.index = refreshes
    env.github.rate_remaining = {"core": 1000, "graphql": 5000}
    env.open_issue(1)
    refreshes.mark(TARGET, 5)

    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert clock.waits == []
    assert reader.requests["core"] == 1  # nothing after the reply below the floor
    assert set(sync.store.marked()) == {(TARGET, 1), (TARGET, 5)}

    # A repository whose installation the index has not looked up yet, marked first: still
    # no core request before the reset.
    env.github.put_item(
        DESKTOP, _issue(3, "Cold", "x", "2026-03-01T00:00:00Z", "2026-03-01T00:00:00Z")
    )
    sync.store.mark(DESKTOP, 3, env.clock() - timedelta(days=1))
    env.step()

    assert reader.requests["core"] == 1
    assert clock.waits == []
    assert set(sync.store.marked()) == {(TARGET, 1), (TARGET, 5), (DESKTOP, 3)}

    clock.now += 65  # the core budget has reset
    env.github.rate_remaining = {"core": 5000, "graphql": 5000}
    env.step()

    assert sync.store.marked() == []
    assert issue_index.view(TARGET, 1, None) is not None
    assert clock.waits == []
