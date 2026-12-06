"""GitHub client acting as the kibitzbot App.

Requests to a repository use an installation token (one hour validity), exchanged with an
App JWT signed by the App private key; the private key never leaves this process. A
repository the App is installed on is read and written with its own installation's token.
A repository without the App is read with the token of ``public_read_installation`` when
one is configured: that token sees the repository's public data only, and writes to such a
repository are refused here before any request. Without that setting the repository fails
closed with ``NotInstalled``. Every reader (service, issue index, onboarding) goes through
this one choice, made per repository at its first request and again after
``forget_installations`` (the service calls it when an installation webhook arrives). Pass
``transport`` to substitute the network (tests use ``kibitzbot.testing.fake_github``).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import quote

import httpx
import jwt

from kibitzbot.issue import Issue, IssueComment

log = logging.getLogger(__name__)

_TOKEN_MARGIN = timedelta(minutes=5)
_PAGE = 100
REQUEST_TIMEOUT = 30.0
"""Seconds the client waits for one GitHub response before giving up on it."""
_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "kibitzbot",
}


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class NotInstalled(GitHubError):
    """The App is not installed on the repository and no public-read installation is set."""


class RateLimited(GitHubError):
    """A ``rate_floor`` client holds a request back until the rate-limit resource whose
    remaining budget fell below the floor resets."""

    def __init__(self, resource: str, retry_after: float) -> None:
        super().__init__(
            f"GitHub {resource} budget below the floor: requests resume in {retry_after:.0f}s"
        )
        self.retry_after = retry_after
        """Seconds until requests to the resource are sent again."""


class RepoReader(Protocol):
    """Read-only access to one repository's REST resources (paths below ``/repos/<repo>``)."""

    def get(self, repo: str, path: str, params: Mapping[str, Any] | None = None) -> Any: ...


def read_pages(
    reader: RepoReader, repo: str, path: str, params: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Every item of a paginated list resource."""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = reader.get(repo, path, {**(params or {}), "per_page": _PAGE, "page": page})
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
    closed_by: str | None = None
    """Login of whoever made the close in effect; ``None`` for an open issue."""


APP_SOURCE = "the kibitzbot App's installation token"
PUBLIC_READ_SOURCE = "the token of App installation {installation} (public data, read-only)"


@dataclass(frozen=True, slots=True)
class _Access:
    """How a repository is reached."""

    installation: int
    read_only: bool
    """Read through ``public_read_installation``: no writes, no token for git."""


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
        public_read_installation: int | None = None,
        rate_floor: int | None = None,
        rate_clock: Callable[[], float] = time.time,
    ) -> None:
        """``public_read_installation``: installation whose token reads repositories the App
        is not installed on (their public data only). ``None``: such repositories raise
        ``NotInstalled``.

        ``rate_floor``: when a response reports fewer remaining requests than this in its
        rate-limit resource (``core``, ``graphql``), the next repository requests on that
        resource raise ``RateLimited`` until it resets (``rate_clock``: epoch seconds, as
        in GitHub's reset header). The client never waits by itself, so each caller
        chooses between waiting and postponing its work. The budget is shared with every
        other use of the App."""
        self._app_id = app_id
        self._private_key = private_key
        self._clock = clock
        self._installation_lookup = installation_lookup
        self._public_read_installation = public_read_installation
        self._http = httpx.Client(
            base_url=api_url, transport=transport, timeout=REQUEST_TIMEOUT, headers=_HEADERS
        )
        self._tokens: dict[int, tuple[str, datetime]] = {}
        self._lock = threading.Lock()
        self._accesses: dict[str, _Access] = {}
        self._access_generation = 0
        self._access_lock = threading.Lock()
        self._rate_floor = rate_floor
        self._rate_clock = rate_clock
        self._resume_at: dict[str, float] = {}
        self.requests: Counter[str] = Counter()
        """Requests made, by rate-limit resource."""

    def close(self) -> None:
        self._http.close()

    def revoke_tokens(self) -> None:
        """Revoke every installation token this client holds."""
        with self._lock:
            tokens, self._tokens = list(self._tokens.values()), {}
        for token, _ in tokens:
            self._request("DELETE", "/installation/token", auth=f"token {token}")

    # Authentication ----------------------------------------------------------------

    def _app_jwt(self) -> str:
        now = int(time.time())
        claims = {"iat": now - 60, "exp": now + 9 * 60, "iss": self._app_id}
        return jwt.encode(claims, self._private_key, algorithm="RS256")

    def forget_installations(self) -> None:
        """The App's installations changed: choose each repository's installation (and
        whether it is read-only) afresh at its next request."""
        with self._access_lock:
            self._accesses.clear()
            self._access_generation += 1

    def _access(self, repo: str) -> _Access:
        key = repo.casefold()
        with self._access_lock:
            cached = self._accesses.get(key)
            generation = self._access_generation
        if cached is not None:
            return cached
        found = self._installation_lookup(repo)
        read_only = False
        if found is None:
            self._hold_back("core")  # the lookup is a core request
            try:
                data = self._request("GET", f"/repos/{repo}/installation", auth=self._app_auth())
            except GitHubError as exc:
                if exc.status != 404:
                    raise
                if self._public_read_installation is None:
                    raise NotInstalled(
                        f"{repo}: the App is not installed here and no public-read "
                        "installation is configured ([github] public_read_installation)",
                        404,
                    ) from exc
                found, read_only = self._public_read_installation, True
            else:
                found = int(data["id"])
        access = _Access(found, read_only)
        with self._access_lock:
            # A choice made while the installations changed may be stale: not kept.
            if generation == self._access_generation:
                self._accesses[key] = access
        return access

    def _app_auth(self) -> str:
        return f"Bearer {self._app_jwt()}"

    def _token(self, installation: int) -> str:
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
        self._watch_rate(response)
        if response.status_code >= 400:
            raise GitHubError(f"{method} {path}: HTTP {response.status_code}", response.status_code)
        return response.json() if response.content else None

    def _watch_rate(self, response: httpx.Response) -> None:
        resource = response.headers.get("x-ratelimit-resource")
        self.requests[resource or "other"] += 1
        if resource is None:
            return
        remaining = response.headers.get("x-ratelimit-remaining")
        reset = response.headers.get("x-ratelimit-reset")
        if self._rate_floor is None or remaining is None or reset is None:
            return
        if int(remaining) < self._rate_floor:
            resume_at = int(reset) + 5
            self._resume_at[resource] = resume_at
            log.warning(
                "GitHub %s budget at %s (< %d): holding requests back for %.0fs until its reset",
                resource,
                remaining,
                self._rate_floor,
                max(0.0, resume_at - self._rate_clock()),
            )

    def _hold_back(self, resource: str) -> None:
        """Raise ``RateLimited`` while ``resource`` waits for its reset."""
        resume_at = self._resume_at.get(resource)
        if resume_at is not None and (wait := resume_at - self._rate_clock()) > 0:
            raise RateLimited(resource, wait)

    def _repo(self, method: str, repo: str, path: str, **kwargs: Any) -> Any:
        access = self._access(repo)  # checks the floor before any installation lookup
        self._hold_back("core")  # and again: the lookup's reply may have crossed it
        if method != "GET" and access.read_only:
            raise GitHubError(f"{method} /repos/{repo}{path}: {repo} is read-only for kibitzbot")
        token = self._token(access.installation)
        return self._request(method, f"/repos/{repo}{path}", auth=f"token {token}", **kwargs)

    # Reads -------------------------------------------------------------------------

    def read_source(self, repo: str) -> str:
        """How ``repo`` is read; raises ``NotInstalled`` when it cannot be."""
        access = self._access(repo)
        if access.read_only:
            return PUBLIC_READ_SOURCE.format(installation=access.installation)
        return APP_SOURCE

    def get(self, repo: str, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return self._repo("GET", repo, path, params=params)

    def graphql(
        self, repo: str, query: str, variables: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        """A read-only GraphQL query with the token that reads ``repo``: the whole response,
        whose ``errors`` may accompany partial ``data``."""
        self._hold_back("graphql")
        access = self._access(repo)
        return self._request(
            "POST",
            "/graphql",
            auth=f"token {self._token(access.installation)}",
            json={"query": query, "variables": dict(variables)},
        )

    def labels(self, repo: str) -> list[str]:
        return [label["name"] for label in read_pages(self, repo, "/labels")]

    def issue_labels(self, repo: str, number: int) -> list[str]:
        """The labels the issue has now."""
        return [label["name"] for label in read_pages(self, repo, f"/issues/{number}/labels")]

    def default_branch(self, repo: str) -> str:
        return self._repo("GET", repo, "")["default_branch"]

    def installation_token(self, repo: str) -> str | None:
        """The token git fetches ``repo`` with: its installation's token, or ``None`` for a
        repository read through ``public_read_installation`` (git then reads its public
        data without credentials). Raises ``NotInstalled`` like every other read."""
        access = self._access(repo)
        return None if access.read_only else self._token(access.installation)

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
        closer = data.get("closed_by") or {}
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
            closed_by=closer.get("login") if data["state"] != "open" else None,
        )

    def last_reopener(self, repo: str, number: int) -> str | None:
        """Who reopened the issue last, as its timeline records it; ``None`` if nobody did."""
        reopens = [
            item
            for item in read_pages(self, repo, f"/issues/{number}/timeline")
            if item.get("event") == "reopened"
        ]
        return (reopens[-1].get("actor") or {}).get("login") if reopens else None

    # Writes (only ``kibitzbot.writes`` and the Draft publisher call these) ------------

    def create_issue(self, repo: str, title: str, body: str) -> tuple[int, datetime]:
        """The new issue's number and GitHub's time of its creation."""
        data = self._repo("POST", repo, "/issues", json={"title": title, "body": body})
        return int(data["number"]), _time(data["created_at"])

    def create_comment(self, repo: str, number: int, body: str) -> tuple[int, datetime]:
        """The new comment's id and GitHub's time of its creation."""
        data = self._repo("POST", repo, f"/issues/{number}/comments", json={"body": body})
        return int(data["id"]), _time(data["created_at"])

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

    def reopen_issue(self, repo: str, number: int) -> None:
        self._repo("PATCH", repo, f"/issues/{number}", json={"state": "open"})

    # The App's own webhook (operator setup: ``kibitz webhook``) ----------------------

    def set_webhook(self, url: str, secret: str) -> dict[str, Any]:
        """Point the App's webhook at ``url`` with ``secret`` (JSON payloads, TLS checked);
        returns GitHub's view of the configuration, which never contains the secret."""
        body = {"url": url, "content_type": "json", "secret": secret, "insecure_ssl": "0"}
        return self._request("PATCH", "/app/hook/config", auth=self._app_auth(), json=body)

    def webhook_deliveries(self, limit: int = 20) -> list[dict[str, Any]]:
        """The most recent deliveries of the App's webhook, newest first."""
        return self._request(
            "GET", "/app/hook/deliveries", auth=self._app_auth(), params={"per_page": limit}
        )

    def redeliver(self, delivery_id: int) -> None:
        self._request("POST", f"/app/hook/deliveries/{delivery_id}/attempts", auth=self._app_auth())


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
