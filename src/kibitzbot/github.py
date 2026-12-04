"""GitHub REST clients.

``GitHubApp`` acts as the kibitzbot App: requests to a repository use that repository's
installation token (one hour validity), exchanged with an App JWT signed by the App private
key. The private key never leaves this process. ``PublicGitHub`` reads public repositories
without any credential (onboarding only). Pass ``transport`` to substitute the network
(tests use ``kibitzbot.testing.fake_github``).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import quote

import httpx
import jwt

from kibitzbot.issue import Issue, IssueComment

_TOKEN_MARGIN = timedelta(minutes=5)
_PAGE = 100
_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "kibitzbot",
}


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RepoReader(Protocol):
    """Read-only access to one repository's REST resources (paths below ``/repos/<repo>``)."""

    def get(self, repo: str, path: str, params: Mapping[str, Any] | None = None) -> Any: ...


def read_pages(reader: RepoReader, repo: str, path: str) -> list[dict[str, Any]]:
    """Every item of a paginated list resource."""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = reader.get(repo, path, {"per_page": _PAGE, "page": page})
        items.extend(batch)
        if len(batch) < _PAGE:
            return items
        page += 1


@dataclass(frozen=True, slots=True)
class IssueSnapshot:
    """An issue as fetched for a run: the thread plus the fields the workflow checks."""

    issue: Issue
    open: bool
    is_pull_request: bool


class GitHubApp:
    def __init__(
        self,
        app_id: str,
        private_key: str,
        *,
        api_url: str = "https://api.github.com",
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        installation_lookup: Callable[[str], int | None] = lambda repo: None,
    ) -> None:
        self._app_id = app_id
        self._private_key = private_key
        self._clock = clock
        self._installation_lookup = installation_lookup
        self._http = httpx.Client(
            base_url=api_url, transport=transport, timeout=30.0, headers=_HEADERS
        )
        self._tokens: dict[int, tuple[str, datetime]] = {}
        self._installations: dict[str, int] = {}
        self._lock = threading.Lock()

    def close(self) -> None:
        self._http.close()

    # Authentication ----------------------------------------------------------------

    def _app_jwt(self) -> str:
        now = int(time.time())
        claims = {"iat": now - 60, "exp": now + 9 * 60, "iss": self._app_id}
        return jwt.encode(claims, self._private_key, algorithm="RS256")

    def _installation_id(self, repo: str) -> int:
        key = repo.casefold()
        if key in self._installations:
            return self._installations[key]
        found = self._installation_lookup(repo)
        if found is None:
            data = self._request("GET", f"/repos/{repo}/installation", auth=self._app_auth())
            found = int(data["id"])
        self._installations[key] = found
        return found

    def _app_auth(self) -> str:
        return f"Bearer {self._app_jwt()}"

    def _token(self, repo: str) -> str:
        installation = self._installation_id(repo)
        with self._lock:
            cached = self._tokens.get(installation)
            if cached and cached[1] - _TOKEN_MARGIN > self._clock():
                return cached[0]
            data = self._request(
                "POST",
                f"/app/installations/{installation}/access_tokens",
                auth=self._app_auth(),
            )
            expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
            self._tokens[installation] = (data["token"], expires)
            return data["token"]

    def _request(self, method: str, path: str, *, auth: str, **kwargs: Any) -> Any:
        response = self._http.request(method, path, headers={"Authorization": auth}, **kwargs)
        return _json(response, method, path)

    def _repo(self, method: str, repo: str, path: str, **kwargs: Any) -> Any:
        return self._request(
            method, f"/repos/{repo}{path}", auth=f"token {self._token(repo)}", **kwargs
        )

    # Reads -------------------------------------------------------------------------

    def is_installed(self, repo: str) -> bool:
        """Whether the App is installed on ``repo`` (asks GitHub, ignoring cached lookups)."""
        try:
            self._request("GET", f"/repos/{repo}/installation", auth=self._app_auth())
        except GitHubError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def get(self, repo: str, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return self._repo("GET", repo, path, params=params)

    def labels(self, repo: str) -> list[str]:
        return [label["name"] for label in read_pages(self, repo, "/labels")]

    def default_branch_head(self, repo: str) -> str:
        branch = self._repo("GET", repo, "")["default_branch"]
        return self._repo("GET", repo, f"/commits/{branch}")["sha"]

    def issue(self, repo: str, number: int) -> IssueSnapshot:
        data = self._repo("GET", repo, f"/issues/{number}")
        comments = tuple(
            IssueComment(
                id=c["id"],
                author=c["user"]["login"],
                author_association=c.get("author_association", "NONE"),
                body=c.get("body") or "",
                created_at=_time(c["created_at"]),
            )
            for c in read_pages(self, repo, f"/issues/{number}/comments")
        )
        return IssueSnapshot(
            issue=Issue(
                number=data["number"],
                title=data["title"],
                body=data.get("body") or "",
                author=data["user"]["login"],
                created_at=_time(data["created_at"]),
                comments=comments,
            ),
            open=data["state"] == "open",
            is_pull_request="pull_request" in data,
        )

    # Writes (only ``kibitzbot.writes`` and the Draft publisher call these) ------------

    def create_issue(self, repo: str, title: str, body: str) -> int:
        return int(
            self._repo("POST", repo, "/issues", json={"title": title, "body": body})["number"]
        )

    def create_comment(self, repo: str, number: int, body: str) -> int:
        return int(
            self._repo("POST", repo, f"/issues/{number}/comments", json={"body": body})["id"]
        )

    def add_reaction(self, repo: str, number: int, content: str) -> None:
        self._repo("POST", repo, f"/issues/{number}/reactions", json={"content": content})

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        """Add existing labels. GitHub creates any label it does not know, so callers pass
        only names taken from ``labels(repo)``."""
        self._repo("POST", repo, f"/issues/{number}/labels", json={"labels": labels})

    def remove_label(self, repo: str, number: int, label: str) -> None:
        """Remove a label from the issue; a label the issue no longer has is not an error."""
        try:
            self._repo("DELETE", repo, f"/issues/{number}/labels/{quote(label, safe='')}")
        except GitHubError as exc:
            if exc.status != 404:
                raise

    def close_issue(self, repo: str, number: int, state_reason: str) -> None:
        self._repo(
            "PATCH",
            repo,
            f"/issues/{number}",
            json={"state": "closed", "state_reason": state_reason},
        )


class PublicGitHub:
    """Anonymous, read-only access to public repositories.

    GitHub allows 60 such requests per hour per client address; onboarding a repository the
    App is not installed on stays well below that.
    """

    def __init__(
        self,
        *,
        api_url: str = "https://api.github.com",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=api_url, transport=transport, timeout=30.0, headers=_HEADERS
        )

    def close(self) -> None:
        self._http.close()

    def get(self, repo: str, path: str, params: Mapping[str, Any] | None = None) -> Any:
        full = f"/repos/{repo}{path}"
        return _json(self._http.get(full, params=params), "GET", full)


def _json(response: httpx.Response, method: str, path: str) -> Any:
    if response.status_code >= 400:
        raise GitHubError(f"{method} {path}: HTTP {response.status_code}", response.status_code)
    return response.json() if response.content else None


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
