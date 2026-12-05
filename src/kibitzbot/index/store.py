"""SQLite storage of the issue index, in the Orchestrator's state database.

Each item is one row holding its whole record (current values and history), replaced
atomically when the item is fetched again, so a query never sees half an update; a record
read before the stored one (or with an earlier ``updated_at``) does not replace it. Besides
the items: per-repository sync state (when the history was last backfilled and
reconciled) and the items webhooks marked for a refresh.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from kibitzbot.index.records import (
    CommentRecord,
    Event,
    EventKind,
    ItemRecord,
    Revision,
    Text,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS index_items (
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    record TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE TABLE IF NOT EXISTS index_sync (
    repo TEXT PRIMARY KEY COLLATE NOCASE,
    backfilled_at TEXT,
    reconciled_at TEXT
);
CREATE TABLE IF NOT EXISTS index_dirty (
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    marked_at TEXT NOT NULL,
    PRIMARY KEY (repo, number)
);
"""


@dataclass(frozen=True, slots=True)
class SyncState:
    backfilled_at: datetime | None
    """Start of the last complete pass over the repository's history."""
    reconciled_at: datetime | None
    """Start of the last reconciliation (complete or incremental)."""


class IndexStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._local = threading.local()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn().executescript(_SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._path, isolation_level=None, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn = conn
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    # Items ------------------------------------------------------------------------------

    def put(self, record: ItemRecord) -> None:
        """Store ``record`` unless the stored record of the item is newer: read later, or
        with a later ``updated_at``. Clears the item's refresh mark when the mark is older
        than this fetch."""
        with self._transaction() as conn:
            self._clear_mark(conn, record.repo, record.number, record.fetched_at)
            row = conn.execute(
                "SELECT fetched_at, json_extract(record, '$.updated_at') AS updated_at "
                "FROM index_items WHERE repo = ? AND number = ?",
                (record.repo, record.number),
            ).fetchone()
            if row is not None and (
                datetime.fromisoformat(row["fetched_at"]) > record.fetched_at
                or datetime.fromisoformat(row["updated_at"]) > record.updated_at
            ):
                return
            conn.execute(
                "INSERT OR REPLACE INTO index_items VALUES (?, ?, ?, ?, ?)",
                (
                    record.repo,
                    record.number,
                    record.created_at.isoformat(),
                    json.dumps(_encode(record), ensure_ascii=False),
                    record.fetched_at.isoformat(),
                ),
            )

    def delete(self, repo: str, number: int, fetched_at: datetime) -> None:
        """The item no longer exists (deleted or transferred)."""
        with self._transaction() as conn:
            conn.execute("DELETE FROM index_items WHERE repo = ? AND number = ?", (repo, number))
            self._clear_mark(conn, repo, number, fetched_at)

    def get(self, repo: str, number: int) -> ItemRecord | None:
        row = (
            self._conn()
            .execute("SELECT record FROM index_items WHERE repo = ? AND number = ?", (repo, number))
            .fetchone()
        )
        return _decode(json.loads(row["record"])) if row else None

    def items(self, repo: str, created_before: datetime | None = None) -> list[ItemRecord]:
        """Every item of ``repo``, only those created up to ``created_before`` when given."""
        rows = self._conn().execute(
            "SELECT record, created_at FROM index_items WHERE repo = ? ORDER BY number", (repo,)
        )
        return [
            _decode(json.loads(row["record"]))
            for row in rows
            if created_before is None or datetime.fromisoformat(row["created_at"]) <= created_before
        ]

    def numbers(self, repo: str) -> dict[int, bool]:
        """Indexed item numbers of ``repo``, each with whether it is an open pull request."""
        result = {}
        for row in self._conn().execute(
            "SELECT number, record FROM index_items WHERE repo = ?", (repo,)
        ):
            data = json.loads(row["record"])
            result[row["number"]] = data["is_pull_request"] and data["state"] == "open"
        return result

    # Sync state -------------------------------------------------------------------------

    def sync_state(self, repo: str) -> SyncState:
        row = (
            self._conn()
            .execute("SELECT backfilled_at, reconciled_at FROM index_sync WHERE repo = ?", (repo,))
            .fetchone()
        )
        if row is None:
            return SyncState(None, None)
        return SyncState(_time_or_none(row["backfilled_at"]), _time_or_none(row["reconciled_at"]))

    def set_synced(self, repo: str, started_at: datetime, *, complete: bool) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO index_sync (repo, backfilled_at, reconciled_at) VALUES (?, ?, ?) "
                "ON CONFLICT (repo) DO UPDATE SET reconciled_at = excluded.reconciled_at, "
                "backfilled_at = COALESCE(excluded.backfilled_at, index_sync.backfilled_at)",
                (repo, started_at.isoformat() if complete else None, started_at.isoformat()),
            )

    # Refresh marks ----------------------------------------------------------------------

    def mark(self, repo: str, number: int, at: datetime) -> None:
        self._conn().execute(
            "INSERT INTO index_dirty VALUES (?, ?, ?) "
            "ON CONFLICT (repo, number) DO UPDATE SET marked_at = excluded.marked_at",
            (repo, number, at.isoformat()),
        )

    def marked(self) -> list[tuple[str, int]]:
        return [
            (row["repo"], row["number"])
            for row in self._conn().execute(
                "SELECT repo, number FROM index_dirty ORDER BY marked_at, repo, number"
            )
        ]

    @staticmethod
    def _clear_mark(conn: sqlite3.Connection, repo: str, number: int, fetched_at: datetime) -> None:
        conn.execute(
            "DELETE FROM index_dirty WHERE repo = ? AND number = ? AND marked_at <= ?",
            (repo, number, fetched_at.isoformat()),
        )


# Serialization ----------------------------------------------------------------------------


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _time_or_none(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _encode_text(text: Text) -> dict[str, Any]:
    return {
        "current": text.current,
        "edited_bound": _time(text.edited_bound),
        "revisions": None
        if text.revisions is None
        else [[r.edited_at.isoformat(), r.text] for r in text.revisions],
    }


def _decode_text(data: dict[str, Any]) -> Text:
    revisions = data["revisions"]
    return Text(
        current=data["current"],
        edited_bound=_time_or_none(data["edited_bound"]),
        revisions=None
        if revisions is None
        else tuple(Revision(datetime.fromisoformat(at), text) for at, text in revisions),
    )


def _encode(record: ItemRecord) -> dict[str, Any]:
    return {
        "repo": record.repo,
        "number": record.number,
        "is_pull_request": record.is_pull_request,
        "author": record.author,
        "created_at": record.created_at.isoformat(),
        "title": record.title,
        "body": _encode_text(record.body),
        "state": record.state,
        "state_reason": record.state_reason,
        "labels": list(record.labels),
        "updated_at": record.updated_at.isoformat(),
        "fetched_at": record.fetched_at.isoformat(),
        "comments": [
            {
                "id": c.id,
                "author": c.author,
                "association": c.association,
                "created_at": c.created_at.isoformat(),
                "body": _encode_text(c.body),
            }
            for c in record.comments
        ],
        "events": [
            {
                "kind": e.kind.value,
                "at": e.at.isoformat(),
                "label": e.label,
                "title_from": e.title_from,
                "title_to": e.title_to,
                "reason": e.reason,
                "pr_repo": e.pr_repo,
                "pr_number": e.pr_number,
                "pr_merged_at": _time(e.pr_merged_at),
                "pr_closed_at": _time(e.pr_closed_at),
                "commit": e.commit,
            }
            for e in record.events
        ],
    }


def _decode(data: dict[str, Any]) -> ItemRecord:
    return ItemRecord(
        repo=data["repo"],
        number=data["number"],
        is_pull_request=data["is_pull_request"],
        author=data["author"],
        created_at=datetime.fromisoformat(data["created_at"]),
        title=data["title"],
        body=_decode_text(data["body"]),
        state=data["state"],
        state_reason=data["state_reason"],
        labels=tuple(data["labels"]),
        updated_at=datetime.fromisoformat(data["updated_at"]),
        fetched_at=datetime.fromisoformat(data["fetched_at"]),
        comments=tuple(
            CommentRecord(
                id=c["id"],
                author=c["author"],
                association=c["association"],
                created_at=datetime.fromisoformat(c["created_at"]),
                body=_decode_text(c["body"]),
            )
            for c in data["comments"]
        ),
        events=tuple(
            Event(
                kind=EventKind(e["kind"]),
                at=datetime.fromisoformat(e["at"]),
                label=e["label"],
                title_from=e["title_from"],
                title_to=e["title_to"],
                reason=e["reason"],
                pr_repo=e["pr_repo"],
                pr_number=e["pr_number"],
                pr_merged_at=_time_or_none(e["pr_merged_at"]),
                pr_closed_at=_time_or_none(e["pr_closed_at"]),
                commit=e["commit"],
            )
            for e in data["events"]
        ),
    )
