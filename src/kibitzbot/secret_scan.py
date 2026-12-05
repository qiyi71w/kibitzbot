"""Pre-write secret scan: the one check every outgoing text passes before it is sent.

Outgoing text is anything kibitzbot puts on GitHub or into an alert: issue comments,
Drafts and alert reasons. Callers scan *all* of a run's outgoing text before executing
*any* of its writes; a finding blocks every write of that run (see
``kibitzbot.writes.WritePublisher``). Alerts cannot carry a secret at all:
``kibitzbot.alerts.Alert`` redacts its reason on construction.

Findings name the pattern and where it was found, never the matched text.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

PATTERNS: Sequence[tuple[str, re.Pattern[str]]] = (
    ("google-oauth-access-token", re.compile(r"ya29\.[0-9A-Za-z_-]{10,}")),
    ("google-oauth-refresh-token", re.compile(r"(?<![\w/])1//[0-9A-Za-z_-]{10,}")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")),
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("kuma-push-url", re.compile(r"/api/push/[A-Za-z0-9][A-Za-z0-9_-]*")),
)
"""Pattern name and expression: Google OAuth access (``ya29.``) and refresh (``1//``)
tokens, GitHub tokens (``ghs_``, ``ghp_``, ``github_pat_`` and the other ``gh?_``
prefixes), PEM private key headers and Uptime Kuma push URLs (``/api/push/`` in the path).
A refresh token may follow any separator (``key:1//…``, ``"1//…"``); one inside a word or
right after a ``/`` is part of a path, such as ``…/v1//…`` in a URL."""


@dataclass(frozen=True, slots=True)
class SecretFinding:
    pattern: str
    where: str
    """Caller's label for the text, e.g. ``comment`` or ``Draft``."""


def scan(text: str) -> tuple[str, ...]:
    """Names of the patterns found in ``text``, in ``PATTERNS`` order."""
    return tuple(name for name, pattern in PATTERNS if pattern.search(text))


def scan_texts(texts: Iterable[tuple[str, str]]) -> tuple[SecretFinding, ...]:
    """Scan ``(where, text)`` pairs; every finding, in input order."""
    return tuple(SecretFinding(name, where) for where, text in texts for name in scan(text))


def describe(findings: Iterable[SecretFinding]) -> str:
    """Findings as text safe to log or alert, e.g. ``github-token in comment``."""
    return "; ".join(f"{f.pattern} in {f.where}" for f in findings)


def redact(text: str) -> str:
    """``text`` with every match replaced by ``[redacted <pattern>]``."""
    for name, pattern in PATTERNS:
        text = pattern.sub(f"[redacted {name}]", text)
    return text
