"""Fake GitHub REST API for tests: an in-memory App installation with repositories.

``FakeGitHub.transport()`` plugs into ``GitHubApp(transport=...)``; ``serve_http`` exposes
the same fake over local HTTP for code that only takes a base URL. App JWTs are verified
against the App's public key and repository calls need an installation token covering
that repository. Every non-GET repository request is recorded in ``writes``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

DEFAULT_LABELS = (
    "bug",
    "documentation",
    "duplicate",
    "enhancement",
    "good first issue",
    "help wanted",
    "invalid",
    "question",
    "wontfix",
)
"""Labels GitHub creates in a new repository."""


def generate_app_key() -> tuple[str, str]:
    """A fresh RSA key pair as PEM strings: ``(private, public)``."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private, public


@dataclass
class FakeRepo:
    full_name: str
    installation_id: int | None
    """``None``: the App is not installed on this repository."""
    labels: list[str]
    head_sha: str
    public: bool = False
    """Public repository: any installation's token may read it (GET and GraphQL), as GitHub
    lets an installation token read public data."""
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    reactions: dict[int, list[str]] = field(default_factory=dict)
    """Reaction contents per issue, as added by the App."""
    timelines: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    """``/issues/<n>/timeline`` per item (set with ``put_item``)."""
    threads: dict[int, dict[str, Any]] = field(default_factory=dict)
    """GraphQL ``issueOrPullRequest`` object per item (set with ``put_item``)."""
    files: dict[str, str] = field(default_factory=dict)
    """Files of the default branch (``main``) at ``head_sha``, by path."""
    languages: dict[str, int] = field(default_factory=dict)
    label_descriptions: dict[str, str] = field(default_factory=dict)
    fork_of: str | None = None


@dataclass(frozen=True)
class RecordedWrite:
    method: str
    path: str
    body: dict[str, Any] | None


class FakeGitHub:
    def __init__(self, app_id: str, public_key: str) -> None:
        self.app_id = app_id
        self._public_key = public_key
        self.repos: dict[str, FakeRepo] = {}
        self.writes: list[RecordedWrite] = []
        self.requests: list[tuple[str, str]] = []
        self._tokens: dict[str, int] = {}
        self.revoked: list[int] = []
        """Installations whose tokens were revoked (``DELETE /installation/token``)."""
        self.hook: dict[str, Any] = {}
        """The App's webhook configuration as last set (secret included)."""
        self.rate_remaining: dict[str, int] | None = None
        """When set: remaining requests per rate-limit resource (``core``, ``graphql``),
        sent in ``X-RateLimit-*`` headers and counted down per request; the reset is a
        minute after ``rate_clock`` (epoch seconds)."""
        self.rate_clock: Callable[[], float] = time.time
        self.graphql_page_size = 100
        """Nodes per page of every GraphQL connection (GitHub serves at most 100)."""
        self.graphql_unavailable: set[str] = set()
        """GraphQL operations (``Thread``, ``ThreadComments``, ``ThreadTimeline``,
        ``ThreadEdits``, ``CommentEdits``) answered with errors and no data."""
        self.graphql_nulled: dict[str, str] = {}
        """Per item operation (``Thread``, ``ThreadComments``...): the field GitHub nulled
        because resolving it failed (``repository``, ``issueOrPullRequest`` or a field of
        the item such as ``timelineItems``), answered as ``null`` along with an error while
        the rest of the data stays."""
        self._ids = iter(range(1000, 10**9))
        self._lock = threading.Lock()
        self.clock: Callable[[], datetime] = lambda: datetime(2026, 12, 1, tzinfo=UTC)
        """GitHub's time: the ``created_at`` of the issues and comments the App creates."""

    def _created_at(self) -> str:
        return self.clock().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Setup ----------------------------------------------------------------------------

    def add_repo(
        self,
        full_name: str,
        installation_id: int | None,
        *,
        labels: tuple[str, ...] = DEFAULT_LABELS,
        head_sha: str = "c0ffee" * 10 + "c0ff",
        public: bool = False,
    ) -> FakeRepo:
        repo = FakeRepo(full_name, installation_id, list(labels), head_sha, public)
        self.repos[full_name.casefold()] = repo
        return repo

    def add_issue(
        self,
        repo: str,
        number: int,
        *,
        title: str,
        body: str,
        author: str,
        association: str = "NONE",
        state: str = "open",
    ) -> dict[str, Any]:
        issue = {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "user": {"login": author, "type": "User"},
            "author_association": association,
            "created_at": "2026-11-30T08:00:00Z",
            "updated_at": "2026-11-30T08:00:00Z",
            "labels": [],
        }
        self.repos[repo.casefold()].issues[number] = issue
        self.repos[repo.casefold()].comments.setdefault(number, [])
        return issue

    def add_comment(
        self, repo: str, number: int, *, author: str, body: str, association: str = "NONE"
    ) -> dict[str, Any]:
        comment = {
            "id": next(self._ids),
            "user": {"login": author, "type": "User"},
            "author_association": association,
            "body": body,
            "created_at": "2026-11-30T09:00:00Z",
        }
        self.repos[repo.casefold()].comments[number].append(comment)
        return comment

    def put_item(
        self,
        repo: str,
        issue: dict[str, Any],
        timeline: Sequence[dict[str, Any]] = (),
        thread: dict[str, Any] | None = None,
    ) -> None:
        """Set an issue or pull request (``issue`` as the REST API returns it, with
        ``pull_request`` for a pull request), its timeline and its GraphQL object for the
        issue-index reads. ``thread=None`` answers GraphQL with no data for the item."""
        fake = self.repos[repo.casefold()]
        number = issue["number"]
        fake.issues[number] = issue
        fake.comments[number] = [
            {k: e[k] for k in ("id", "user", "author_association", "body", "created_at")}
            for e in timeline
            if e.get("event") == "commented"
        ]
        fake.timelines[number] = list(timeline)
        if thread is None:
            fake.threads.pop(number, None)
        else:
            fake.threads[number] = thread

    def delete_item(self, repo: str, number: int) -> None:
        fake = self.repos[repo.casefold()]
        for table in (fake.issues, fake.comments, fake.timelines, fake.threads):
            table.pop(number, None)

    # Inspection -----------------------------------------------------------------------

    def writes_to(self, repo: str) -> list[RecordedWrite]:
        prefix = f"/repos/{repo}/".casefold()
        return [w for w in self.writes if w.path.casefold().startswith(prefix)]

    def issues_of(self, repo: str) -> dict[int, dict[str, Any]]:
        return self.repos[repo.casefold()].issues

    def labels_of(self, repo: str, number: int) -> list[str]:
        return [label["name"] for label in self.repos[repo.casefold()].issues[number]["labels"]]

    def reactions_of(self, repo: str, number: int) -> list[str]:
        return self.repos[repo.casefold()].reactions.get(number, [])

    def comments_of(self, repo: str, number: int) -> list[dict[str, Any]]:
        return self.repos[repo.casefold()].comments[number]

    # HTTP -----------------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            return self._handle(request)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        response = self._route(request)
        if self.rate_remaining is not None and request.url.path.startswith(("/repos/", "/graphql")):
            resource = "graphql" if request.url.path == "/graphql" else "core"
            self.rate_remaining[resource] -= 1
            response.headers.update(
                {
                    "x-ratelimit-resource": resource,
                    "x-ratelimit-remaining": str(self.rate_remaining[resource]),
                    "x-ratelimit-reset": str(int(self.rate_clock()) + 60),
                }
            )
        return response

    def _route(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.requests.append((method, path))
        body = json.loads(request.content) if request.content else None
        if method != "GET" and path.startswith("/repos/"):
            self.writes.append(RecordedWrite(method, path, body))
        auth = request.headers.get("Authorization", "")

        if m := re.fullmatch(r"/app/installations/(\d+)/access_tokens", path):
            if method != "POST" or not self._valid_jwt(auth):
                return _status(401)
            token = f"ghs_fake{next(self._ids)}"
            self._tokens[token] = int(m.group(1))
            expires = datetime.now(UTC) + timedelta(hours=1)
            return httpx.Response(
                201, json={"token": token, "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ")}
            )
        if path == "/installation/token" and method == "DELETE":
            installation = self._tokens.pop(auth.removeprefix("token "), None)
            if installation is None:
                return _status(401)
            self.revoked.append(installation)
            return httpx.Response(204)
        if path == "/app/hook/config" and method == "PATCH" and body is not None:
            if not self._valid_jwt(auth):
                return _status(401)
            self.hook.update(body)
            shown = {k: v for k, v in self.hook.items() if k != "secret"}
            return httpx.Response(200, json={**shown, "secret": "********"})
        if path == "/graphql" and method == "POST" and body is not None:
            return self._graphql(auth, body)
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)(/.*)?", path)
        if not m or m.group(1).casefold() not in self.repos:
            return _status(404)
        repo = self.repos[m.group(1).casefold()]
        rest = m.group(2) or ""
        if rest == "/installation":
            if not self._valid_jwt(auth):
                return _status(401)
            if repo.installation_id is None:
                return _status(404)
            return httpx.Response(200, json={"id": repo.installation_id})
        if not self._may_access(repo, auth, method):
            return _status(401)
        return self._repo_call(repo, method, rest, body, request)

    def _may_access(self, repo: FakeRepo, auth: str, method: str) -> bool:
        """The token's installation covers the repository, or the repository is public and
        the request only reads."""
        installation = self._tokens.get(auth.removeprefix("token "))
        if installation is None:
            return False
        return installation == repo.installation_id or (repo.public and method == "GET")

    def _graphql(self, auth: str, body: dict[str, Any]) -> httpx.Response:
        """The issue-index queries, told apart by operation name, with every connection
        (comments, timeline items, edit histories) served ``graphql_page_size`` nodes per
        page from the ``put_item`` object; cursors are node offsets."""
        variables = body.get("variables") or {}
        named = re.match(r"\s*query\s+(\w+)", body.get("query") or "")
        operation = named.group(1) if named else "Thread"
        if operation in self.graphql_unavailable:
            return httpx.Response(
                200, json={"data": None, "errors": [{"message": f"{operation} unavailable"}]}
            )
        after = variables.get("after")
        if operation == "CommentEdits":
            found = self._comment_node(str(variables.get("id")))
            if found is not None and not self._may_access(found[0], auth, "GET"):
                return _status(401)
            node = None if found is None else {"userContentEdits": self._page(found[1], after)}
            return httpx.Response(200, json={"data": {"node": node}})
        key = f"{variables.get('owner')}/{variables.get('name')}".casefold()
        repo = self.repos.get(key)
        if repo is None or not self._may_access(repo, auth, "GET"):
            return _status(401)
        thread = repo.threads.get(variables.get("number"))
        item: dict[str, Any] | None
        if thread is None:
            item = None
        elif operation == "Thread":
            item = {**thread}
            for field_name in ("userContentEdits", "timelineItems"):
                if field_name in thread:
                    item[field_name] = self._page(thread[field_name], None)
            if "comments" in thread:
                item["comments"] = self._page(thread["comments"], None, self._first_comment_page)
        elif operation == "ThreadComments":
            item = {"comments": self._page(thread.get("comments"), after, self._first_comment_page)}
        elif operation == "ThreadTimeline":
            item = {"timelineItems": self._page(thread.get("timelineItems"), after)}
        elif operation == "ThreadEdits":
            item = {"userContentEdits": self._page(thread.get("userContentEdits"), after)}
        else:
            return _status(400)
        data: dict[str, Any] = {"repository": {"issueOrPullRequest": item}}
        nulled = self.graphql_nulled.get(operation)
        if nulled is None:
            return httpx.Response(200, json={"data": data})
        if nulled == "repository":
            data["repository"] = None
            path = ["repository"]
        elif nulled == "issueOrPullRequest" or item is None:
            data["repository"]["issueOrPullRequest"] = None
            path = ["repository", "issueOrPullRequest"]
        else:
            item[nulled] = None
            path = ["repository", "issueOrPullRequest", nulled]
        errors = [{"message": f"resolving {nulled} failed", "path": path}]
        return httpx.Response(200, json={"data": data, "errors": errors})

    def _page(
        self,
        connection: dict[str, Any] | None,
        after: str | None,
        each: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        nodes = (connection or {}).get("nodes") or []
        start = int(after) if after else 0
        end = start + self.graphql_page_size
        return {
            "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)},
            "nodes": [each(n) if each and n else n for n in nodes[start:end]],
        }

    def _first_comment_page(self, comment: dict[str, Any]) -> dict[str, Any]:
        node = {**comment, "id": _comment_node_id(comment)}
        if "userContentEdits" in comment:
            node["userContentEdits"] = self._page(comment["userContentEdits"], None)
        return node

    def _comment_node(self, node_id: str) -> tuple[FakeRepo, dict[str, Any] | None] | None:
        """The repository holding the comment with GraphQL ``id`` ``node_id`` and that
        comment's edit history."""
        for repo in self.repos.values():
            for thread in repo.threads.values():
                for comment in (thread.get("comments") or {}).get("nodes") or []:
                    if comment and _comment_node_id(comment) == node_id:
                        return repo, comment.get("userContentEdits")
        return None

    def _repo_call(
        self,
        repo: FakeRepo,
        method: str,
        rest: str,
        body: dict[str, Any] | None,
        request: httpx.Request,
    ) -> httpx.Response:
        if method == "GET" and rest == "":
            return httpx.Response(
                200,
                json={
                    "full_name": repo.full_name,
                    "default_branch": "main",
                    "private": not repo.public,
                    "fork": repo.fork_of is not None,
                    "parent": {"full_name": repo.fork_of} if repo.fork_of else None,
                    "archived": False,
                },
            )
        if method == "GET" and rest == "/commits/main":
            return httpx.Response(200, json={"sha": repo.head_sha})
        if method == "GET" and rest == "/labels":
            return _page(
                request,
                [
                    {"name": name, "description": repo.label_descriptions.get(name)}
                    for name in repo.labels
                ],
            )
        if method == "GET" and rest == "/issues":
            # Like GitHub for an App without the Pull requests permission: issues only.
            since = request.url.params.get("since")
            listed = sorted(
                (
                    i
                    for i in repo.issues.values()
                    if "pull_request" not in i
                    and (since is None or i.get("updated_at", i["created_at"]) >= since)
                ),
                key=lambda i: (i.get("updated_at", i["created_at"]), i["number"]),
            )
            return _page(request, listed)
        if m := re.fullmatch(r"/issues/(\d+)/timeline", rest):
            number = int(m.group(1))
            if method != "GET" or number not in repo.issues:
                return _status(404)
            return _page(request, repo.timelines.get(number, []))
        if method == "GET" and rest == "/languages":
            return httpx.Response(200, json=repo.languages)
        if method == "GET" and rest == "/branches/main":
            commit = {"sha": repo.head_sha, "commit": {"tree": {"sha": _TREE_SHA}}}
            return httpx.Response(200, json={"name": "main", "commit": commit})
        if method == "GET" and rest == f"/git/trees/{_TREE_SHA}":
            entries = [
                {"path": path, "type": "blob", "sha": _blob_sha(text)}
                for path, text in sorted(repo.files.items())
            ]
            return httpx.Response(200, json={"sha": _TREE_SHA, "tree": entries, "truncated": False})
        if m := re.fullmatch(r"/git/blobs/(\w+)", rest):
            blobs = {_blob_sha(text): text for text in repo.files.values()}
            if method != "GET" or m.group(1) not in blobs:
                return _status(404)
            content = base64.b64encode(blobs[m.group(1)].encode()).decode()
            return httpx.Response(200, json={"content": content, "encoding": "base64"})
        if method == "POST" and rest == "/issues" and body is not None:
            number = max(repo.issues, default=0) + 1
            issue = {
                "number": number,
                "title": body["title"],
                "body": body.get("body", ""),
                "state": "open",
                "user": {"login": "kibitzbot[bot]", "type": "Bot"},
                "author_association": "NONE",
                "created_at": self._created_at(),
                "updated_at": self._created_at(),
                "labels": [],
            }
            repo.issues[number] = issue
            repo.comments[number] = []
            return httpx.Response(201, json=issue)
        if m := re.fullmatch(r"/issues/(\d+)", rest):
            issue = repo.issues.get(int(m.group(1)))
            if issue is None:
                return _status(404)
            if method == "GET":
                return httpx.Response(200, json=issue)
            if method == "PATCH" and body is not None:
                reopened = issue["state"] != "open" and body.get("state") == "open"
                issue.update({k: body[k] for k in ("state", "state_reason") if k in body})
                if body.get("state") == "closed":
                    # Only the App writes through the API here.
                    issue["closed_by"] = {"login": "kibitzbot[bot]", "type": "Bot"}
                elif reopened:
                    # Like GitHub, only a change of state shows in the timeline.
                    repo.timelines.setdefault(int(m.group(1)), []).append(
                        {
                            "event": "reopened",
                            "actor": {"login": "kibitzbot[bot]", "type": "Bot"},
                            "created_at": self._created_at(),
                        }
                    )
                return httpx.Response(200, json=issue)
            return _status(404)
        if m := re.fullmatch(r"/issues/(\d+)/reactions", rest):
            number = int(m.group(1))
            if method != "POST" or body is None or number not in repo.issues:
                return _status(404)
            existing = body["content"] in repo.reactions.setdefault(number, [])
            if not existing:
                repo.reactions[number].append(body["content"])
            return httpx.Response(200 if existing else 201, json={"content": body["content"]})
        if m := re.fullmatch(r"/issues/(\d+)/labels", rest):
            issue = repo.issues.get(int(m.group(1)))
            if method == "GET" and issue is not None:
                return _page(request, issue["labels"])
            if method != "POST" or body is None or issue is None:
                return _status(404)
            # Like GitHub, adding a label the repository lacks creates that label.
            for name in body["labels"]:
                if name.casefold() not in {label.casefold() for label in repo.labels}:
                    repo.labels.append(name)
                if name.casefold() not in {la["name"].casefold() for la in issue["labels"]}:
                    issue["labels"].append({"name": name})
            return httpx.Response(200, json=issue["labels"])
        if m := re.fullmatch(r"/issues/(\d+)/labels/(.+)", rest):
            issue = repo.issues.get(int(m.group(1)))
            if method != "DELETE" or issue is None:
                return _status(404)
            kept = [la for la in issue["labels"] if la["name"].casefold() != m.group(2).casefold()]
            if len(kept) == len(issue["labels"]):
                return _status(404)
            issue["labels"] = kept
            return httpx.Response(200, json=kept)
        if m := re.fullmatch(r"/issues/(\d+)/comments", rest):
            number = int(m.group(1))
            if number not in repo.issues:
                return _status(404)
            if method == "GET":
                return _page(request, repo.comments[number])
            if method == "POST" and body is not None:
                comment = {
                    "id": next(self._ids),
                    "user": {"login": "kibitzbot[bot]", "type": "Bot"},
                    "author_association": "NONE",
                    "body": body["body"],
                    "created_at": self._created_at(),
                }
                repo.comments[number].append(comment)
                return httpx.Response(201, json=comment)
        return _status(404)

    def _valid_jwt(self, auth: str) -> bool:
        try:
            claims = jwt.decode(
                auth.removeprefix("Bearer "), self._public_key, algorithms=["RS256"]
            )
        except jwt.PyJWTError:
            return False
        return str(claims.get("iss")) == self.app_id


_TREE_SHA = "7ree" * 10


def _blob_sha(text: str) -> str:
    """The Git blob id of ``text``, as the tree and blob endpoints name files."""
    data = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _status(code: int) -> httpx.Response:
    return httpx.Response(code, json={"message": "fake GitHub"})


def _comment_node_id(comment: dict[str, Any]) -> str:
    """A comment's GraphQL ``id``: as set in the ``put_item`` object, else derived."""
    return comment.get("id") or f"IC_{comment['databaseId']}"


def _page(request: httpx.Request, items: list[dict[str, Any]]) -> httpx.Response:
    per_page = int(request.url.params.get("per_page", 30))
    page = int(request.url.params.get("page", 1))
    return httpx.Response(200, json=items[(page - 1) * per_page : page * per_page])


@contextmanager
def serve_http(fake: FakeGitHub, port: int = 0) -> Iterator[str]:
    """Serve ``fake`` on 127.0.0.1 (an ephemeral port by default); yields its base URL."""

    class Handler(BaseHTTPRequestHandler):
        def _forward(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            request = httpx.Request(
                self.command,
                f"http://fake{self.path}",
                headers=dict(self.headers.items()),
                content=self.rfile.read(length),
            )
            response = fake.handle(request)
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _forward

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
