"""Read side of the issue index: cutoff views, the MCP query tools and the Classification
prompt's duplicate candidates.

Every read goes through an ``IndexCut``, which is bound to one repository and one cutoff
when it is created and offers no way to change either. A run's cut is made from its
``RunContext`` (``as_of``; ``None`` for live runs, i.e. the index as last synced), so the
MCP tools and the prompt candidates of a run share the same boundary and the agent's
arguments cannot move it. The read side only reads the local index; it holds no GitHub
credentials.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from kibitzbot.context import RunContext
from kibitzbot.index.records import WITHHELD, ItemView, reconstruct
from kibitzbot.index.search import Hit, rank
from kibitzbot.index.store import IndexStore
from kibitzbot.issue import Issue
from kibitzbot.runtime.mcp import RESPONSE_CAP, McpTool, ToolResult

if TYPE_CHECKING:
    from kibitzbot.runtime.phase_runner import RunSpec

SEARCH_TOOL = "search_issues"
THREAD_TOOL = "fetch_issue_thread"
MAX_RESULTS = 10
CANDIDATES = 5
OUTPUT_BUDGET = RESPONSE_CAP
"""Most UTF-8 bytes in one tool reply or in the prompt's candidate list: the MCP server's
cap on a tool result (see ``kibitzbot.runtime.mcp.RESPONSE_CAP``). Replies carry no
``structuredContent``, so the text is the whole result; long threads are paged so the
server never has to cut a reply."""
_PIECE = 1200
"""Most UTF-8 bytes of one slice of a text in a thread page, as written in the reply's JSON
(escapes included); longer texts continue on the next entries."""
_TITLE = 120
_SNIPPET = 300
_LIST = 10


class IndexCut:
    """The index of one repository as it stood at ``as_of`` (``None``: as last synced)."""

    def __init__(self, store: IndexStore, repo: str, as_of: datetime | None) -> None:
        self._store = store
        self.repo = repo
        self.as_of = as_of
        self._views: list[ItemView] | None = None

    def views(self) -> list[ItemView]:
        """Every item visible at the cutoff, loaded once per cut."""
        if self._views is None:
            records = self._store.items(self.repo, created_before=self.as_of)
            self._views = [v for r in records if (v := reconstruct(r, self.as_of)) is not None]
        return self._views

    def get(self, number: int) -> ItemView | None:
        record = self._store.get(self.repo, number)
        return reconstruct(record, self.as_of) if record is not None else None

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        state: str = "all",
        exclude: int | None = None,
        created_before: datetime | None = None,
    ) -> list[Hit]:
        views = [
            v
            for v in self.views()
            if v.number != exclude
            and (state == "all" or v.state == state)
            and (created_before is None or v.created_at < created_before)
        ]
        return rank(query, views, limit)


class IssueIndex:
    """Entry point of the read side; ``tools_for`` and ``duplicate_candidates`` plug into
    ``DockerBackend(run_tools=...)`` and ``ContainerPhaseRunner(duplicate_candidates=...)``."""

    def __init__(self, store: IndexStore) -> None:
        self.store = store

    def cut(self, repo: str, as_of: datetime | None) -> IndexCut:
        return IndexCut(self.store, repo, as_of)

    def view(self, repo: str, number: int, as_of: datetime | None) -> ItemView | None:
        """Any item (a Replay's target included) as it stood at ``as_of``."""
        return self.cut(repo, as_of).get(number)

    def tools_for(self, spec: RunSpec) -> list[McpTool]:
        return index_tools(self.cut(spec.ctx.repo, spec.ctx.as_of))

    def duplicate_candidates(self, ctx: RunContext, issue: Issue) -> str:
        return candidates_text(self.cut(ctx.repo, ctx.as_of), issue)


# Output -------------------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def _status(view: ItemView) -> str:
    kind = "pull request" if view.is_pull_request else "issue"
    state = view.state
    if view.merged_at is not None:
        state = "merged"
    elif view.state_reason:
        state = f"{state}: {view.state_reason}"
    return f"{kind}, {state}"


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _size(text: str) -> int:
    return len(text.encode())


def _slices(text: str) -> list[str]:
    """``text`` cut on character boundaries into slices of at most ``_PIECE`` bytes of
    JSON."""
    pieces, start, used = [], 0, 0
    for i, ch in enumerate(text):
        width = _size(_dump(ch)) - 2
        if used + width > _PIECE:
            pieces.append(text[start:i])
            start, used = i, 0
        used += width
    pieces.append(text[start:])
    return pieces


def summary_line(view: ItemView) -> str:
    labels = f"; labels: {', '.join(view.labels[:_LIST])}" if view.labels else ""
    return (
        f"#{view.number} [{_status(view)}] {_one_line(view.title, _TITLE)} "
        f"(filed {view.created_at.date().isoformat()}{labels})"
    )


def _capped(items: list[Any], key: str, limit: int = _LIST) -> dict[str, Any]:
    data: dict[str, Any] = {key: items[:limit]}
    if len(items) > limit:
        data[f"{key}_not_shown"] = len(items) - limit
    return data


def _header(view: ItemView, limit: int = _LIST) -> dict[str, Any]:
    """The thread's header; ``limit`` caps each of its lists."""
    data: dict[str, Any] = {
        "kind": "pull_request" if view.is_pull_request else "issue",
        "title": _one_line(view.title, 300),
        "author": view.author,
        "created_at": _iso(view.created_at),
        "state": view.state,
        "state_reason": view.state_reason,
        "closed_at": _iso(view.closed_at),
        **_capped(list(view.labels), "labels", limit),
        **_capped(
            [
                {
                    "repo": p.repo,
                    "number": p.number,
                    "via": p.via,
                    "state": p.state,
                    "linked_at": _iso(p.linked_at),
                }
                for p in view.linked_pull_requests
            ],
            "linked_pull_requests",
            limit,
        ),
        "closed_by_commit": view.closed_by_commit or None,
        **_capped(list(view.referencing_commits), "referencing_commits", limit),
    }
    if view.is_pull_request:
        data["merged_at"] = _iso(view.merged_at)
        data["merge_commit"] = view.merge_commit or None
    data["comments"] = len(view.comments)
    return data


def _text_entries(base: dict[str, Any], text: str | None) -> list[dict[str, Any]]:
    """One entry per slice of ``text``; a withheld text is one entry saying so."""
    if text is None:
        return [{**base, "withheld": WITHHELD}]
    pieces = _slices(text)
    if len(pieces) == 1:
        return [{**base, "text": pieces[0]}]
    return [
        {**base, "slice": n, "slices": len(pieces), "text": piece}
        for n, piece in enumerate(pieces, start=1)
    ]


def thread_pages(view: ItemView) -> list[dict[str, Any]]:
    """The thread as pages of at most ``OUTPUT_BUDGET`` bytes (as JSON): the first page has
    the header; then the body and the comments in order, long texts in slices. A header
    whose lists would not fit shows fewer of each and says how many are not shown."""
    entries = _text_entries({"part": "body"}, view.body)
    for n, c in enumerate(view.comments, start=1):
        base = {
            "part": "comment",
            "comment": n,
            "author": c.author,
            "association": c.association,
            "created_at": _iso(c.created_at),
        }
        entries.extend(_text_entries(base, c.body))
    envelope = {
        "number": view.number,
        "as_of": _iso(view.as_of),
        "page": 0,
        "pages": 0,
        "comments_after_this_page": len(view.comments),
        "next": f"call {THREAD_TOOL} with number={view.number} and page=000",
    }
    headers = [_header(view, limit) for limit in (_LIST, 5, 2)]
    header = next(
        (
            h
            for h in headers
            if _size(_dump({**envelope, "header": h, "entries": []})) <= OUTPUT_BUDGET
        ),
        _header(view, 0),
    )
    pages: list[dict[str, Any]] = [{"header": header, "entries": []}]
    for entry in entries:
        page = pages[-1]
        grown = {**envelope, **page, "entries": [*page["entries"], entry]}
        if _size(_dump(grown)) > OUTPUT_BUDGET and (page["entries"] or "header" in page):
            pages.append({"entries": [entry]})
        else:
            page["entries"].append(entry)
    result = []
    finished: set[int] = set()
    for number, page in enumerate(pages, start=1):
        finished.update(
            e["comment"]
            for e in page["entries"]
            if e["part"] == "comment" and e.get("slice") == e.get("slices")
        )
        result.append(
            {
                "number": view.number,
                "as_of": _iso(view.as_of),
                "page": number,
                "pages": len(pages),
                **page,
                "comments_after_this_page": len(view.comments) - len(finished),
                "next": f"call {THREAD_TOOL} with number={view.number} and page={number + 1}"
                if number < len(pages)
                else None,
            }
        )
    return result


def candidates_text(cut: IndexCut, issue: Issue) -> str:
    """Duplicate candidates for ``issue``: earlier items only (a live run has no cutoff, so
    items filed after the issue are left out here as well). At most ``OUTPUT_BUDGET``
    bytes: each candidate gets an equal share, its body snippet shortened to fit."""
    hits = cut.search(
        f"{issue.title}\n{issue.body}",
        limit=CANDIDATES,
        exclude=issue.number,
        created_before=issue.created_at,
    )
    if not hits:
        return "(no similar earlier issues in the index)"
    footer = (
        f"\nUse `{SEARCH_TOOL}` and `{THREAD_TOOL}` of the `kibitz` MCP server to search "
        "further or read a whole thread."
    )
    share = (OUTPUT_BUDGET - _size(footer)) // len(hits) - 1
    blocks = []
    for hit in hits:
        view = hit.view
        block = f"- {summary_line(view)}"
        if view.body is None:
            block += "\n  > (body withheld: edited after the cutoff)"
        elif view.body.strip() and (room := share - _size(block) - len("\n  > ")) > _size("…"):
            snippet = _one_line(view.body, _SNIPPET)
            while _size(snippet) > room:  # strictly shorter each time, and "…" fits
                snippet = snippet[: max(len(snippet) * room // _size(snippet) - 1, 0)] + "…"
            block += f"\n  > {snippet}"
        if _size("\n".join([*blocks, block])) + _size(footer) > OUTPUT_BUDGET:
            break
        blocks.append(block)
    return "\n".join([*blocks, footer])


# MCP tools ----------------------------------------------------------------------------------


def _unexpected(arguments: Mapping[str, Any], allowed: Sequence[str]) -> ToolResult | None:
    extra = sorted(set(arguments) - set(allowed))
    if extra:
        return ToolResult(
            f"unknown argument(s): {', '.join(extra)}. The time boundary of the index is set "
            "by the run and cannot be changed.",
            is_error=True,
        )
    return None


def _positive(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def index_tools(cut: IndexCut) -> list[McpTool]:
    """``search_issues`` and ``fetch_issue_thread`` over ``cut``. Replies are JSON text of
    at most ``OUTPUT_BUDGET`` bytes."""

    def search(arguments: Mapping[str, Any]) -> ToolResult:
        if (error := _unexpected(arguments, ("query", "state", "limit"))) is not None:
            return error
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            return ToolResult("query must be a non-empty string", is_error=True)
        state = arguments.get("state", "all")
        if state not in ("open", "closed", "all"):
            return ToolResult("state must be open, closed or all", is_error=True)
        limit = arguments.get("limit", MAX_RESULTS)
        if not _positive(limit) or limit > MAX_RESULTS:
            return ToolResult(f"limit must be an integer from 1 to {MAX_RESULTS}", is_error=True)
        reply: dict[str, Any] = {"as_of": _iso(cut.as_of), "results": []}
        for hit in cut.search(query, limit=limit, state=state):
            view = hit.view
            result = {
                "number": view.number,
                "kind": "pull_request" if view.is_pull_request else "issue",
                "title": _one_line(view.title, _TITLE),
                "state": view.state,
                "state_reason": view.state_reason,
                "created_at": _iso(view.created_at),
                "labels": list(view.labels[:_LIST]),
            }
            if _size(_dump({**reply, "results": [*reply["results"], result]})) > OUTPUT_BUDGET:
                break
            reply["results"].append(result)
        return ToolResult(_dump(reply))

    def fetch(arguments: Mapping[str, Any]) -> ToolResult:
        if (error := _unexpected(arguments, ("number", "page"))) is not None:
            return error
        number = arguments.get("number")
        if not _positive(number):
            return ToolResult("number must be a positive integer", is_error=True)
        page = arguments.get("page", 1)
        if not _positive(page):
            return ToolResult("page must be a positive integer", is_error=True)
        view = cut.get(number)
        if view is None:
            # The same answer whether the item does not exist or is past the cutoff.
            return ToolResult(f"#{number} is not in the issue index for this run", is_error=True)
        pages = thread_pages(view)
        if page > len(pages):
            return ToolResult(f"#{number} has {len(pages)} page(s)", is_error=True)
        return ToolResult(_dump(pages[page - 1]))

    return [
        McpTool(
            name=SEARCH_TOOL,
            description=(
                "Search this repository's issues and pull requests (title, body and comments) "
                "in kibitzbot's local index. Results reflect the repository at this run's "
                "time boundary: number, title, state and labels of the best matches."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Words to look for."},
                    "state": {"type": "string", "enum": ["open", "closed", "all"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            call=search,
        ),
        McpTool(
            name=THREAD_TOOL,
            description=(
                "Read one issue or pull request from kibitzbot's local index as of this run's "
                "time boundary, one page at a time: page 1 has title, state, labels and "
                "linked pull requests, then the body and the comments follow in order. "
                "`pages` and `next` tell how to read the rest. A text edited after the "
                "boundary is withheld instead of shown."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "number": {"type": "integer", "minimum": 1},
                    "page": {"type": "integer", "minimum": 1, "description": "Default 1."},
                },
                "required": ["number"],
                "additionalProperties": False,
            },
            call=fetch,
        ),
    ]
