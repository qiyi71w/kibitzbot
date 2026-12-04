"""Build GitHub webhook deliveries for tests: payloads, headers and signatures.

Payloads carry only the fields kibitzbot reads, in GitHub's shapes.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

from kibitzbot.service import signature

_delivery_ids = itertools.count(1)


def delivery(
    event: str, payload: dict[str, Any], secret: bytes, *, delivery_id: str | None = None
) -> tuple[dict[str, str], bytes]:
    """Headers and body of a signed delivery."""
    body = json.dumps(payload).encode()
    headers = {
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery_id or f"delivery-{next(_delivery_ids)}",
        "X-Hub-Signature-256": signature(secret, body),
        "Content-Type": "application/json",
    }
    return headers, body


def _user(login: str, kind: str = "User") -> dict[str, Any]:
    return {"login": login, "type": kind}


def _issue(
    number: int, author: str, association: str, *, title: str, body: str, state: str
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "user": _user(author),
        "author_association": association,
    }


def issue_opened(
    repo: str,
    number: int,
    author: str,
    *,
    association: str = "NONE",
    title: str = "Synthetic issue",
    body: str = "Synthetic body.",
    installation_id: int = 1,
) -> dict[str, Any]:
    return {
        "action": "opened",
        "issue": _issue(number, author, association, title=title, body=body, state="open"),
        "repository": {"full_name": repo},
        "sender": _user(author),
        "installation": {"id": installation_id},
    }


def issue_reopened(
    repo: str,
    number: int,
    sender: str,
    *,
    issue_author: str = "reporter",
    issue_association: str = "NONE",
) -> dict[str, Any]:
    return {
        "action": "reopened",
        "issue": _issue(
            number,
            issue_author,
            issue_association,
            title="Synthetic issue",
            body="Synthetic body.",
            state="open",
        ),
        "repository": {"full_name": repo},
        "sender": _user(sender),
    }


def issue_closed(
    repo: str, number: int, sender: str, *, issue_author: str = "reporter"
) -> dict[str, Any]:
    return {
        "action": "closed",
        "issue": _issue(
            number,
            issue_author,
            "NONE",
            title="Synthetic issue",
            body="Synthetic body.",
            state="closed",
        ),
        "repository": {"full_name": repo},
        "sender": _user(sender),
    }


def issue_edited(
    repo: str,
    number: int,
    editor: str,
    body: str,
    *,
    issue_author: str = "reporter",
    issue_association: str = "NONE",
) -> dict[str, Any]:
    """The issue body edited by ``editor``; ``body`` is the new body."""
    return {
        "action": "edited",
        "issue": _issue(
            number,
            issue_author,
            issue_association,
            title="Synthetic issue",
            body=body,
            state="open",
        ),
        "changes": {"body": {"from": "Synthetic body."}},
        "repository": {"full_name": repo},
        "sender": _user(editor),
    }


def issue_comment(
    repo: str,
    number: int,
    commenter: str,
    body: str,
    *,
    association: str = "NONE",
    issue_author: str = "reporter",
    issue_association: str = "NONE",
    issue_state: str = "open",
    comment_id: int = 1,
    commenter_type: str = "User",
    action: str = "created",
    created_at: str = "2026-12-01T12:00:00Z",
) -> dict[str, Any]:
    """``created_at``: when GitHub says the comment was made (ISO 8601)."""
    return {
        "action": action,
        "issue": _issue(
            number,
            issue_author,
            issue_association,
            title="Synthetic issue",
            body="Synthetic body.",
            state=issue_state,
        ),
        "comment": {
            "id": comment_id,
            "body": body,
            "user": _user(commenter, commenter_type),
            "author_association": association,
            "created_at": created_at,
        },
        "repository": {"full_name": repo},
        "sender": _user(commenter, commenter_type),
    }


def installation(
    action: str, installation_id: int, account: str, repos: list[str]
) -> dict[str, Any]:
    return {
        "action": action,
        "installation": {"id": installation_id, "account": _user(account)},
        "repositories": [{"full_name": r} for r in repos],
        "sender": _user(account),
    }


def installation_repositories(
    installation_id: int, account: str, *, added: list[str], removed: list[str]
) -> dict[str, Any]:
    return {
        "action": "added" if added else "removed",
        "installation": {"id": installation_id, "account": _user(account)},
        "repositories_added": [{"full_name": r} for r in added],
        "repositories_removed": [{"full_name": r} for r in removed],
        "sender": _user(account),
    }
