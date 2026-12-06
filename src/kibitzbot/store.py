"""SQLite state: events, installations, issue states, the run queue, runs, writes, Drafts,
quota readings and samples, the queue pause, Follow-up events with their merge windows,
and Replay samples and jobs.

Every public method runs in its own transaction unless called inside ``transaction()``,
which groups several calls into one atomic unit. Connections are per thread, so the
webhook threads and the worker thread can share one ``Store``.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from kibitzbot.harness import SessionUsage, TokenUsage
from kibitzbot.harness.agy import QuotaBucket, QuotaReading
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import WriteStage
from kibitzbot.quota import Pool, RunType
from kibitzbot.workflow_state import IssueState

_REPLAY_SAMPLES_TABLE = """
CREATE TABLE IF NOT EXISTS replay_samples (
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    candidate TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    body TEXT,
    author TEXT NOT NULL,
    created_at TEXT NOT NULL,
    labels TEXT NOT NULL,
    filed_labels TEXT NOT NULL,
    fix_pr INTEGER,
    merge_commit TEXT,
    pre_fix_commit TEXT,
    pr_commits TEXT,
    excluded TEXT,
    selected_at TEXT NOT NULL,
    PRIMARY KEY (repo, number, candidate)
);
"""

_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS events (
    delivery_id TEXT PRIMARY KEY,
    event TEXT NOT NULL,
    payload TEXT NOT NULL,
    received_at TEXT NOT NULL,
    handled_at TEXT,
    outcome TEXT
);
CREATE TABLE IF NOT EXISTS installations (
    repo TEXT PRIMARY KEY COLLATE NOCASE,
    installation_id INTEGER NOT NULL,
    account TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS issues (
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    state TEXT NOT NULL,
    conversation_id TEXT,
    cumulative TEXT,
    no_close INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    lane TEXT NOT NULL,
    lane_rank INTEGER NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    run_type TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    enqueued_at TEXT NOT NULL,
    finished_at TEXT,
    result TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL,
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    phase TEXT NOT NULL,
    model TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error_kind TEXT,
    audit TEXT,
    verdict TEXT,
    conversation_id TEXT,
    usage_delta TEXT,
    exec_log_ref TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS drafts (
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    shadow_repo TEXT NOT NULL COLLATE NOCASE,
    shadow_number INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo, number),
    UNIQUE (shadow_repo, shadow_number)
);
CREATE TABLE IF NOT EXISTS draft_openings (
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    job_id INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE TABLE IF NOT EXISTS close_attempts (
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE TABLE IF NOT EXISTS draft_posts (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    shadow_comment_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS writes (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL,
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    op TEXT NOT NULL,
    payload TEXT NOT NULL,
    disposition TEXT NOT NULL,
    draft_post_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS label_additions (
    job_id INTEGER NOT NULL,
    label TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (job_id, label)
);
CREATE TABLE IF NOT EXISTS reviews (
    comment_id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    draft_post_id INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    decision TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trigger_log (
    repo TEXT NOT NULL COLLATE NOCASE,
    actor TEXT NOT NULL COLLATE NOCASE,
    at TEXT NOT NULL,
    accepted INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS stage_overrides (
    repo TEXT PRIMARY KEY COLLATE NOCASE,
    stage TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_readings (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    error_kind TEXT,
    buckets TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_samples (
    id INTEGER PRIMARY KEY,
    run_type TEXT NOT NULL,
    pool TEXT NOT NULL,
    delta REAL NOT NULL,
    job_id INTEGER NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS queue_pause (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    reason TEXT NOT NULL,
    detail TEXT NOT NULL,
    since TEXT NOT NULL,
    until TEXT
);
CREATE TABLE IF NOT EXISTS follow_up_events (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    delivery_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    association TEXT NOT NULL,
    reporter TEXT NOT NULL,
    comment_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    at TEXT NOT NULL,
    status TEXT NOT NULL,
    job_id INTEGER,
    note TEXT
);
CREATE TABLE IF NOT EXISTS follow_up_windows (
    repo TEXT NOT NULL COLLATE NOCASE,
    number INTEGER NOT NULL,
    due_at TEXT NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE TABLE IF NOT EXISTS replay_jobs (
    job_id INTEGER PRIMARY KEY,
    commit_id TEXT NOT NULL,
    source TEXT,
    clone_facts TEXT,
    conversation_id TEXT,
    cumulative TEXT
);
"""
    + _REPLAY_SAMPLES_TABLE
)

_ISSUE_COLUMNS = {
    "classification": "TEXT",
    "recorded_context": "TEXT",
    "closed_at": "TEXT",
    "reopen_comment": "INTEGER",
    "closed_as_duplicate_of": "INTEGER",
}
"""Issue columns added after the first release, added to older databases on open."""

_JOB_COLUMNS = {
    "run_type": "TEXT",
    "pinned_source": "TEXT",
    "pinned_commit": "TEXT",
}
"""Job columns added after the first release, added to older databases on open."""

_RUN_COLUMNS = {
    "discarded_at": "TEXT",
}
"""Run columns added after the first release, added to older databases on open."""

_REPLAY_SAMPLE_COLUMNS = {"pr_commits": "TEXT"}
"""Replay sample columns added after the first release, added to older databases on open.
The ``candidate`` key column came later still: it is part of the primary key, so an older
table is rebuilt (``Store._key_samples_by_candidate``)."""

_REPLAY_JOB_COLUMNS = {
    "candidate": "TEXT NOT NULL DEFAULT ''",
    "candidate_profile": "TEXT",
    "candidate_profile_digest": "TEXT",
    "candidate_dir": "TEXT",
    "candidate_image_digest": "TEXT",
}
"""Replay job columns added after the first release, added to older databases on open: the
candidate profile a job runs with (``CandidateSnapshot``); ``candidate`` is its key, empty
for a job of the service's deployed profile."""

_DRAFT_OPENING_COLUMNS = {"job_id": "INTEGER NOT NULL DEFAULT 0"}
"""Draft opening columns added after the first release, added to older databases on open;
an opening noted before has job 0 (unknown)."""

_CLOSE_ATTEMPT_COLUMNS = {"job_id": "INTEGER NOT NULL DEFAULT 0"}
"""Close attempt columns added after the first release, added to older databases on open;
an attempt noted before has job 0 (unknown)."""


class Lane(StrEnum):
    """Queue lanes; every queued live job runs before any Replay job."""

    LIVE = "live"
    REPLAY = "replay"

    @property
    def rank(self) -> int:
        return 0 if self is Lane.LIVE else 1


class WriteDisposition(StrEnum):
    EXECUTED = "executed"
    """Carried out on GitHub."""
    DRAFTED = "drafted"
    """Above the effective write stage: shown in a Draft instead."""
    REFUSED = "refused"
    """Never allowed, e.g. closing an issue marked never-close."""


class JobKind(StrEnum):
    TRIAGE = "triage"
    FOLLOW_UP = "follow_up"
    REOPEN = "reopen"
    """Reopen an issue kibitzbot closed as a duplicate, for its Reporter's reply: one write,
    no phase."""
    REPLAY_PRE_FIX = "replay_pre_fix"
    """Replay at the first parent of the fix's merge commit: Classification, then
    Reproduction when needed."""
    REPLAY_POST_FIX = "replay_post_fix"
    """Replay at the fix's merge commit: Classification only."""

    @property
    def is_replay(self) -> bool:
        return self in (JobKind.REPLAY_PRE_FIX, JobKind.REPLAY_POST_FIX)


class FollowUpStatus(StrEnum):
    """Where a Follow-up event stands."""

    PENDING = "pending"
    """In its issue's open merge window."""
    BATCHED = "batched"
    """Released in a batch: handled by the Follow-up job ``job_id``."""
    THROTTLED = "throttled"
    """Over a rate limit, at arrival or at release: only counted."""
    DEGRADED = "degraded"
    """In a third-party batch below the Quota reserve: ignored."""
    DROPPED = "dropped"
    """The issue left the states Follow-ups run in before the window ended."""


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"


class ReviewDecision(StrEnum):
    APPROVE = "approve"
    WITHDRAW = "withdraw"


class PauseReason(StrEnum):
    LOGIN = "login"
    """The Harness login has expired."""
    QUOTA = "quota"
    """A quota pool is exhausted."""


@dataclass(frozen=True, slots=True)
class Pause:
    """The queue is paused: no job starts until the condition clears."""

    reason: PauseReason
    detail: str
    """What showed the condition, e.g. which pool is at 0."""
    since: datetime
    until: datetime | None
    """Not before this time: a quota pause waits for the pool's reset, a login pause for
    the next periodic reading."""


@dataclass(frozen=True, slots=True)
class TimedReading:
    at: datetime
    reading: QuotaReading


@dataclass(frozen=True, slots=True)
class EventRow:
    delivery_id: str
    event: str
    payload: dict[str, Any]
    received_at: datetime


@dataclass(frozen=True, slots=True)
class IssueRecord:
    repo: str
    number: int
    state: IssueState
    conversation_id: str | None
    cumulative: SessionUsage | None
    no_close: bool
    last_error: str | None
    updated_at: datetime
    classification: str | None = None
    """The Classification ``primary`` kibitzbot last published for the issue."""
    recorded_context: tuple[str, ...] = ()
    """Facts Follow-up Verdicts recorded (platform, version, ...), oldest first."""
    closed_at: datetime | None = None
    """When the issue was last closed; ``None`` while it is open."""
    reopen_comment: int = 0
    """The Reporter's comment that queued kibitzbot's reopen of the issue; 0 for none."""
    closed_as_duplicate_of: int = 0
    """The issue kibitzbot's duplicate Classification named before the issue was reopened
    after kibitzbot closed it; 0 when unknown or never reopened."""


@dataclass(frozen=True, slots=True)
class FollowUpEvent:
    id: int
    repo: str
    number: int
    kind: str
    """``comment``, ``comment_edited`` or ``body_edited`` (``kibitzbot.issue.ChangeKind``)."""
    actor: str
    association: str
    reporter: str
    """The issue's Reporter when the event arrived."""
    comment_id: int
    body: str
    at: datetime
    status: FollowUpStatus
    job_id: int | None
    note: str | None = None
    """Why the event was throttled, degraded or dropped."""


@dataclass(frozen=True, slots=True)
class Job:
    id: int
    lane: Lane
    kind: JobKind
    repo: str
    number: int
    source: str
    status: JobStatus
    run_type: RunType
    attempts: int
    enqueued_at: datetime
    result: str | None
    priority: int = 0
    """Queue order within the lane: lower runs first."""
    pinned_source: str | None = None
    """The clone the job's first run used; ``None`` until it has one."""
    pinned_commit: str | None = None
    """The commit the job's first run was pinned to; every later run of the job (after a
    re-queue or a restart) uses it too."""


@dataclass(frozen=True, slots=True)
class RunRow:
    id: int
    job_id: int
    phase: Phase
    error_kind: ErrorKind | None
    audit: AuditStatus | None
    verdict: dict[str, Any] | None
    note: str | None
    exec_log_ref: str | None = None


@dataclass(frozen=True, slots=True)
class DraftRow:
    repo: str
    number: int
    shadow_repo: str
    shadow_number: int
    posts: int
    review: ReviewDecision | None
    """Latest review of the latest post, ``None`` when it has none."""


@dataclass(frozen=True, slots=True)
class ReplaySample:
    """A closed issue chosen for Replay, as selected: the issue as filed, the fix that
    closed it and the two commits, or why it cannot be replayed."""

    repo: str
    number: int
    title: str
    """As filed."""
    body: str | None
    """As filed; ``None`` when the issue index withholds it (the sample is excluded)."""
    author: str
    created_at: datetime
    """The Replay's ``as_of``, for both versions."""
    labels: tuple[str, ...]
    """The issue's labels today: the actual result Classification is scored against."""
    filed_labels: tuple[str, ...]
    """Labels the issue already had when it was filed (set by its issue template)."""
    fix_pr: int | None
    merge_commit: str | None
    """The fix's merge commit: the post-fix version."""
    pre_fix_commit: str | None
    """First parent of ``merge_commit``: the pre-fix version."""
    pr_commits: tuple[tuple[str, int], ...]
    """The commits only the fix pull request brings (``rev-list <merge>^1..<merge>``, the
    merge commit included), each with the length of its shortest unambiguous prefix in the
    source clone; empty for a sample selected before they were recorded."""
    excluded: str | None
    """Why the sample is not run; ``None`` when it is runnable."""
    selected_at: datetime
    candidate: str = ""
    """The profile the sample was selected for: empty for the service's deployed profile,
    else a candidate profile's ``CandidateSnapshot.key``. Each has its own selection of
    the issue, its own jobs and its own results."""

    def commit_for(self, kind: JobKind) -> str | None:
        """The commit the sample's ``kind`` of Replay job runs on: a job on any other commit
        replays an earlier selection (another fix) and is no result of this one."""
        if kind is JobKind.REPLAY_PRE_FIX:
            return self.pre_fix_commit
        if kind is JobKind.REPLAY_POST_FIX:
            return self.merge_commit
        raise ValueError(f"{kind} is not a Replay job kind")


@dataclass(frozen=True, slots=True)
class CandidateSnapshot:
    """A candidate profile as recorded when its Replay job was queued (``kibitz replay run
    --candidate``): the job runs with this, not with a profile the service loaded."""

    profile: str
    """The profile file's content (YAML) as read and checked when queued."""
    profile_digest: str
    """SHA-256 of the profile file's bytes."""
    directory: str
    """The candidate directory, laid out like ``profiles_dir``: the job's Exec image
    definition is read from its ``images/`` when the job runs."""
    image_digest: str | None
    """Content digest of the Exec image definition the profile uses
    (``kibitzbot.runtime.images.content_digest``); ``None`` when the profile names an image
    used as is."""

    @property
    def key(self) -> str:
        """The candidate's identity in Replay samples, jobs and results: both digests, so a
        changed profile or image definition is another candidate."""
        return f"{self.profile_digest}:{self.image_digest or '-'}"


def candidate_digests(key: str) -> tuple[str, str | None]:
    """The profile digest and the Exec image definition digest (``None`` for an image used
    as is) that make up a ``CandidateSnapshot.key``."""
    profile, _, image = key.partition(":")
    return profile, None if image == "-" else image


@dataclass(frozen=True, slots=True)
class ReplayJobRow:
    """What a Replay job runs on and the conversation it has so far."""

    job_id: int
    commit: str
    source: str | None
    """The restricted clone the job's runs used, once built."""
    clone_facts: dict[str, Any] | None
    """What the check of that clone found (commits, refs, remotes)."""
    conversation_id: str | None
    cumulative: SessionUsage | None
    candidate: CandidateSnapshot | None = None
    """The candidate profile the job runs with; ``None`` for the service's deployed one."""

    @property
    def candidate_key(self) -> str:
        return self.candidate.key if self.candidate is not None else ""


class Store:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._local = threading.local()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn().executescript(_SCHEMA)
        for table, added in (
            ("jobs", _JOB_COLUMNS),
            ("issues", _ISSUE_COLUMNS),
            ("runs", _RUN_COLUMNS),
            ("replay_samples", _REPLAY_SAMPLE_COLUMNS),
            ("replay_jobs", _REPLAY_JOB_COLUMNS),
            ("draft_openings", _DRAFT_OPENING_COLUMNS),
            ("close_attempts", _CLOSE_ATTEMPT_COLUMNS),
        ):
            columns = self._columns(table)
            for name, kind in added.items():
                if name not in columns:
                    self._conn().execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        # Overrides at a write stage that no longer exists (``labels``, ``comments``,
        # ``close-duplicates``) go: with two stages only ``shadow`` lowers anything, and
        # no override leaves the profile's stage in effect.
        self._conn().execute(
            "DELETE FROM stage_overrides WHERE stage NOT IN (?, ?)",
            tuple(stage.value for stage in WriteStage),
        )
        # Deliveries for repositories without a profile were stored whole by earlier
        # releases; routing now drops their payload, so drop the ones kept before.
        self._conn().execute(
            "UPDATE events SET payload = '' WHERE outcome = 'ignored: no profile' AND payload != ''"
        )
        self._key_samples_by_candidate()

    def _columns(self, table: str) -> set[str]:
        return {r["name"] for r in self._conn().execute(f"PRAGMA table_info({table})")}

    def _key_samples_by_candidate(self) -> None:
        """Rebuild a ``replay_samples`` table from before candidate profiles with the
        ``candidate`` column in its primary key; its samples are the deployed profile's."""
        if "candidate" in self._columns("replay_samples"):
            return
        with self.transaction():
            columns = self._columns("replay_samples")
            if "candidate" in columns:  # another process rebuilt it meanwhile
                return
            conn = self._conn()
            conn.execute("ALTER TABLE replay_samples RENAME TO replay_samples_before_candidates")
            conn.execute(_REPLAY_SAMPLES_TABLE)
            names = ", ".join(sorted(columns))
            conn.execute(
                f"INSERT INTO replay_samples ({names})"  # noqa: S608 - the table's own columns
                f" SELECT {names} FROM replay_samples_before_candidates"
            )
            conn.execute("DROP TABLE replay_samples_before_candidates")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._path, isolation_level=None, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
            self._local.depth = 0
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def transaction(self) -> Iterator[None]:
        conn = self._conn()
        if self._local.depth:
            self._local.depth += 1
            try:
                yield
            finally:
                self._local.depth -= 1
            return
        conn.execute("BEGIN IMMEDIATE")
        self._local.depth = 1
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
        finally:
            self._local.depth = 0

    def _exec(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self.transaction():
            return self._conn().execute(sql, params)

    def _rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self._conn().execute(sql, params).fetchall()

    # Events -------------------------------------------------------------------------

    def insert_event(self, delivery_id: str, event: str, payload: str, now: datetime) -> bool:
        """Persist a delivery; ``False`` when that delivery id was already stored."""
        cur = self._exec(
            "INSERT OR IGNORE INTO events (delivery_id, event, payload, received_at)"
            " VALUES (?, ?, ?, ?)",
            (delivery_id, event, payload, _ts(now)),
        )
        return cur.rowcount == 1

    def pending_events(self) -> list[EventRow]:
        return [
            EventRow(r["delivery_id"], r["event"], json.loads(r["payload"]), _dt(r["received_at"]))
            for r in self._rows(
                "SELECT * FROM events WHERE handled_at IS NULL ORDER BY received_at, rowid"
            )
        ]

    def oldest_pending_event(self) -> datetime | None:
        """When the oldest stored, not yet handled delivery arrived."""
        rows = self._rows("SELECT MIN(received_at) AS at FROM events WHERE handled_at IS NULL")
        return _dt(rows[0]["at"]) if rows[0]["at"] else None

    def pending_event_count(self) -> int:
        """How many stored deliveries are not yet handled."""
        rows = self._rows("SELECT COUNT(*) AS n FROM events WHERE handled_at IS NULL")
        return int(rows[0]["n"])

    def finish_event(
        self, delivery_id: str, outcome: str, now: datetime, *, keep_payload: bool = True
    ) -> None:
        """Record the delivery as handled; without ``keep_payload`` only its id, event name,
        times and outcome stay."""
        self._exec(
            "UPDATE events SET handled_at = ?, outcome = ?,"
            " payload = CASE WHEN ? THEN payload ELSE '' END WHERE delivery_id = ?",
            (_ts(now), outcome, keep_payload, delivery_id),
        )

    def event_outcome(self, delivery_id: str) -> str | None:
        rows = self._rows("SELECT outcome FROM events WHERE delivery_id = ?", (delivery_id,))
        return rows[0]["outcome"] if rows else None

    def event_comment(self, delivery_id: str) -> int:
        """The id of the comment a stored delivery carries; 0 when it carries none."""
        rows = self._rows("SELECT payload FROM events WHERE delivery_id = ?", (delivery_id,))
        if not rows or not rows[0]["payload"]:
            return 0
        return int((json.loads(rows[0]["payload"]).get("comment") or {}).get("id") or 0)

    # Installations ------------------------------------------------------------------

    def set_installation(self, repo: str, installation_id: int, account: str) -> None:
        self._exec(
            "INSERT INTO installations (repo, installation_id, account) VALUES (?, ?, ?)"
            " ON CONFLICT (repo) DO UPDATE SET installation_id = excluded.installation_id,"
            " account = excluded.account",
            (repo, installation_id, account),
        )

    def remove_installation_repo(self, repo: str) -> None:
        self._exec("DELETE FROM installations WHERE repo = ?", (repo,))

    def remove_installation(self, installation_id: int) -> None:
        self._exec("DELETE FROM installations WHERE installation_id = ?", (installation_id,))

    def installation_for(self, repo: str) -> int | None:
        rows = self._rows("SELECT installation_id FROM installations WHERE repo = ?", (repo,))
        return rows[0]["installation_id"] if rows else None

    def installations(self) -> dict[str, int]:
        return {
            r["repo"]: r["installation_id"]
            for r in self._rows("SELECT * FROM installations ORDER BY repo")
        }

    # Issues -------------------------------------------------------------------------

    def get_issue(self, repo: str, number: int) -> IssueRecord | None:
        rows = self._rows("SELECT * FROM issues WHERE repo = ? AND number = ?", (repo, number))
        return _issue(rows[0]) if rows else None

    def issues(self) -> list[IssueRecord]:
        return [_issue(r) for r in self._rows("SELECT * FROM issues ORDER BY repo, number")]

    def set_state(
        self,
        repo: str,
        number: int,
        state: IssueState,
        now: datetime,
        *,
        last_error: str | None = None,
    ) -> None:
        self._exec(
            "INSERT INTO issues (repo, number, state, last_error, updated_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT (repo, number) DO UPDATE SET"
            " state = excluded.state, last_error = excluded.last_error,"
            " updated_at = excluded.updated_at",
            (repo, number, state.value, last_error, _ts(now)),
        )

    def save_session(
        self, repo: str, number: int, conversation_id: str, cumulative: SessionUsage | None
    ) -> None:
        self._exec(
            "UPDATE issues SET conversation_id = ?, cumulative = ? WHERE repo = ? AND number = ?",
            (conversation_id, _json(cumulative), repo, number),
        )

    def reset_session(self, repo: str, number: int) -> None:
        """Forget the issue's conversation: its next run starts a new one."""
        self._exec(
            "UPDATE issues SET conversation_id = NULL, cumulative = NULL"
            " WHERE repo = ? AND number = ?",
            (repo, number),
        )

    def set_no_close(self, repo: str, number: int) -> None:
        """Mark the issue never-close, permanently: no close of it is executed again."""
        self._exec("UPDATE issues SET no_close = 1 WHERE repo = ? AND number = ?", (repo, number))

    def mark_reopened(self, repo: str, number: int, now: datetime, *, comment: int = 0) -> None:
        """An issue kibitzbot closed is open again: mark it never-close, note what it was
        closed as and ``comment`` (the Reporter's comment that queued kibitzbot's reopen; 0
        for none), forget its conversation, and end its unfinished triage jobs, which may hold
        Verdicts and writes from before the reopen. The triage the caller queues next starts
        from scratch in a new session.

        What it was closed as is the newest duplicate Classification the live job that closed
        it (the close executed, or sent with its outcome unknown) had finished by then: not one
        the same job ran after the close. Nothing when the job is unknown (a close sent before
        close attempts noted their job)."""
        with self.transaction():
            self.set_no_close(repo, number)
            closes = self._rows(
                "SELECT job_id, created_at AS at FROM writes WHERE repo = ? AND number = ?"
                " AND op = 'close' AND disposition = ?"
                " UNION ALL SELECT job_id, started_at FROM close_attempts"
                " WHERE repo = ? AND number = ?",
                (repo, number, WriteDisposition.EXECUTED.value, repo, number),
            )
            runs = self._rows(
                "SELECT job_id, finished_at, verdict FROM runs WHERE repo = ? AND number = ?"
                " AND phase = ? AND error_kind IS NULL AND verdict IS NOT NULL"
                " AND finished_at IS NOT NULL"
                " AND job_id IN (SELECT id FROM jobs WHERE lane = ?) ORDER BY id DESC",
                (repo, number, Phase.CLASSIFICATION.value, Lane.LIVE.value),
            )
            duplicate_of = next(
                (
                    int(verdict.get("duplicate_of") or 0)
                    for r in runs
                    if (verdict := json.loads(r["verdict"])).get("primary") == "duplicate"
                    and any(
                        c["job_id"] == r["job_id"] and _dt(r["finished_at"]) <= _dt(c["at"])
                        for c in closes
                    )
                ),
                0,
            )
            self._conn().execute(
                "UPDATE issues SET closed_as_duplicate_of = ?, reopen_comment = ?"
                " WHERE repo = ? AND number = ?",
                (duplicate_of, comment, repo, number),
            )
            self.reset_session(repo, number)
            for job in self.unfinished_jobs(Lane.LIVE):
                if (
                    job.kind is JobKind.TRIAGE
                    and job.repo.casefold() == repo.casefold()
                    and job.number == number
                ):
                    self.finish_job(job.id, "superseded: issue reopened", now)

    def set_classification(self, repo: str, number: int, primary: str) -> None:
        self._exec(
            "UPDATE issues SET classification = ? WHERE repo = ? AND number = ?",
            (primary, repo, number),
        )

    def add_recorded_context(self, repo: str, number: int, items: list[str]) -> None:
        """Append Follow-up context facts, skipping ones already recorded."""
        with self.transaction():
            record = self.get_issue(repo, number)
            if record is None:
                return
            merged = list(record.recorded_context)
            merged += [item for item in items if item.strip() and item not in merged]
            self._conn().execute(
                "UPDATE issues SET recorded_context = ? WHERE repo = ? AND number = ?",
                (json.dumps(merged, ensure_ascii=False), repo, number),
            )

    def set_closed(self, repo: str, number: int, at: datetime | None) -> None:
        """Record that the issue was closed at ``at``, or reopened (``None``)."""
        self._exec(
            "UPDATE issues SET closed_at = ? WHERE repo = ? AND number = ?",
            (_ts(at) if at else None, repo, number),
        )

    def closed_before(self, cutoff: datetime) -> list[IssueRecord]:
        """Issues closed at or before ``cutoff`` and not reopened since."""
        return [
            _issue(r)
            for r in self._rows(
                "SELECT * FROM issues WHERE closed_at IS NOT NULL AND closed_at <= ?"
                " ORDER BY repo, number",
                (_ts(cutoff),),
            )
        ]

    # Write stage overrides ---------------------------------------------------------

    def set_stage_override(self, repo: str, stage: WriteStage, now: datetime) -> None:
        self._exec(
            "INSERT INTO stage_overrides (repo, stage, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT (repo) DO UPDATE SET stage = excluded.stage,"
            " updated_at = excluded.updated_at",
            (repo, stage.value, _ts(now)),
        )

    def stage_override(self, repo: str) -> WriteStage | None:
        rows = self._rows("SELECT stage FROM stage_overrides WHERE repo = ?", (repo,))
        return WriteStage(rows[0]["stage"]) if rows else None

    # Queue --------------------------------------------------------------------------

    def enqueue(
        self,
        lane: Lane,
        kind: JobKind,
        repo: str,
        number: int,
        source: str,
        now: datetime,
        *,
        priority: int = 0,
        run_type: RunType | None = None,
    ) -> int:
        """Queue a job; an unfinished job of the same kind for the issue is reused.

        ``run_type`` decides the job's Quota reserve gate; by default Replay-lane jobs are
        ``replay_pre_fix`` and live jobs ``triage``.
        """
        if run_type is None:
            run_type = _default_run_type(lane)
        with self.transaction():
            existing = self._rows(
                "SELECT id FROM jobs WHERE kind = ? AND repo = ? AND number = ? AND lane = ?"
                " AND status != ?",
                (kind.value, repo, number, lane.value, JobStatus.DONE.value),
            )
            if existing:
                return existing[0]["id"]
            cur = self._conn().execute(
                "INSERT INTO jobs (lane, lane_rank, priority, kind, repo, number, source,"
                " status, run_type, enqueued_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    lane.value,
                    lane.rank,
                    priority,
                    kind.value,
                    repo,
                    number,
                    source,
                    JobStatus.QUEUED.value,
                    run_type.value,
                    _ts(now),
                ),
            )
            return int(cur.lastrowid or 0)

    def next_job(self, eligible: Callable[[Job], bool] = lambda job: True) -> Job | None:
        """The queued job ``claim`` would take; ``None`` while another job runs.

        The queue runs one job at a time across all projects: live before Replay, then
        lower ``priority`` first, then oldest first, skipping jobs ``eligible`` holds back.
        """
        with self.transaction():
            if self._rows("SELECT 1 FROM jobs WHERE status = ?", (JobStatus.RUNNING.value,)):
                return None
            return next((job for job in self.jobs(JobStatus.QUEUED) if eligible(job)), None)

    def claim(self, eligible: Callable[[Job], bool] = lambda job: True) -> Job | None:
        """Mark ``next_job`` running and return it; ``None`` when there is none or the queue
        is paused. The pause is read in the claiming transaction, so a pause committed before
        it (by the heartbeat's quota reading, say) holds every job."""
        with self.transaction():
            if self.pause() is not None:
                return None
            job = self.next_job(eligible)
            if job is None:
                return None
            self._conn().execute(
                "UPDATE jobs SET status = ?, attempts = attempts + 1 WHERE id = ?",
                (JobStatus.RUNNING.value, job.id),
            )
            return self.job(job.id)

    def job(self, job_id: int) -> Job:
        return _job(self._rows("SELECT * FROM jobs WHERE id = ?", (job_id,))[0])

    def jobs(self, status: JobStatus) -> list[Job]:
        return [
            _job(r)
            for r in self._rows(
                "SELECT * FROM jobs WHERE status = ? ORDER BY lane_rank, priority, id",
                (status.value,),
            )
        ]

    def finish_job(self, job_id: int, result: str, now: datetime) -> None:
        self._exec(
            "UPDATE jobs SET status = ?, result = ?, finished_at = ? WHERE id = ?",
            (JobStatus.DONE.value, result, _ts(now), job_id),
        )

    def requeue_job(self, job_id: int, reason: str) -> None:
        self._exec(
            "UPDATE jobs SET status = ?, result = ? WHERE id = ?",
            (JobStatus.QUEUED.value, reason, job_id),
        )

    def set_job_class(self, job_id: int, run_type: RunType, priority: int) -> None:
        """Change a queued job's run type (its Quota reserve gate) and queue priority."""
        self._exec(
            "UPDATE jobs SET run_type = ?, priority = ? WHERE id = ?",
            (run_type.value, priority, job_id),
        )

    def pin_job(self, job_id: int, source: Path, commit: str) -> None:
        """Record the clone and commit the job's runs use from now on."""
        self._exec(
            "UPDATE jobs SET pinned_source = ?, pinned_commit = ? WHERE id = ?",
            (str(source), commit, job_id),
        )

    def count_started_jobs(self, kind: JobKind, repo: str, number: int, since: datetime) -> int:
        """Jobs of ``kind`` for the issue whose first phase run started after ``since``: a
        job counts when it runs, however long it was queued, and not before."""
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM jobs WHERE kind = ? AND repo = ? AND number = ?"
            " AND (SELECT MIN(started_at) FROM runs WHERE runs.job_id = jobs.id) > ?",
            (kind.value, repo, number, _ts(since)),
        )
        return int(rows[0]["n"])

    def recover(self) -> int:
        """After a restart: jobs left running go back to the queue. Returns their count."""
        return self._exec(
            "UPDATE jobs SET status = ? WHERE status = ?",
            (JobStatus.QUEUED.value, JobStatus.RUNNING.value),
        ).rowcount

    def unfinished_jobs(self, lane: Lane) -> list[Job]:
        """Queued and running jobs of ``lane``, oldest first."""
        return [
            _job(r)
            for r in self._rows(
                "SELECT * FROM jobs WHERE lane = ? AND status != ? ORDER BY enqueued_at, id",
                (lane.value, JobStatus.DONE.value),
            )
        ]

    # Runs ---------------------------------------------------------------------------

    def start_run(
        self, job: Job, phase: Phase, model: str | None, conversation_id: str | None, now: datetime
    ) -> int:
        cur = self._exec(
            "INSERT INTO runs (job_id, repo, number, phase, model, conversation_id, started_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job.id, job.repo, job.number, phase.value, model, conversation_id, _ts(now)),
        )
        return int(cur.lastrowid or 0)

    def finish_run(
        self,
        run_id: int,
        now: datetime,
        *,
        error_kind: ErrorKind | None,
        audit: AuditStatus | None,
        verdict: dict[str, Any] | None,
        conversation_id: str | None,
        usage_delta: SessionUsage | None,
        exec_log_ref: str | None,
        note: str | None = None,
    ) -> None:
        self._exec(
            "UPDATE runs SET finished_at = ?, error_kind = ?, audit = ?, verdict = ?,"
            " conversation_id = COALESCE(?, conversation_id), usage_delta = ?,"
            " exec_log_ref = ?, note = ? WHERE id = ?",
            (
                _ts(now),
                error_kind.value if error_kind else None,
                audit.value if audit else None,
                json.dumps(verdict) if verdict is not None else None,
                conversation_id,
                _json(usage_delta),
                exec_log_ref,
                note,
                run_id,
            ),
        )

    def completed_runs(self, job_id: int) -> dict[Phase, RunRow]:
        """Phases of the job that already produced a usable Verdict, latest per phase;
        runs ``discard_runs`` set aside do not count."""
        rows = self._rows(
            "SELECT * FROM runs WHERE job_id = ? AND finished_at IS NOT NULL"
            " AND error_kind IS NULL AND verdict IS NOT NULL AND discarded_at IS NULL"
            " ORDER BY id",
            (job_id,),
        )
        return {Phase(r["phase"]): _run(r) for r in rows}

    def discard_runs(self, job_id: int, now: datetime) -> None:
        """Set the job's runs so far aside: its next run starts again at the first phase.
        They stay recorded."""
        self._exec(
            "UPDATE runs SET discarded_at = ? WHERE job_id = ? AND discarded_at IS NULL",
            (_ts(now), job_id),
        )

    def run_count(self, job_id: int) -> int:
        """Phase runs started for the job so far."""
        rows = self._rows("SELECT COUNT(*) AS n FROM runs WHERE job_id = ?", (job_id,))
        return int(rows[0]["n"])

    def runs_for(self, repo: str, number: int) -> list[RunRow]:
        return [
            _run(r)
            for r in self._rows(
                "SELECT * FROM runs WHERE repo = ? AND number = ? ORDER BY id", (repo, number)
            )
        ]

    def note_run(self, job_id: int, phase: Phase, note: str) -> None:
        """Add ``note`` to the job's latest run of ``phase``."""
        self._exec(
            "UPDATE runs SET note = COALESCE(note || '; ', '') || ? WHERE id ="
            " (SELECT MAX(id) FROM runs WHERE job_id = ? AND phase = ?)",
            (note, job_id, phase.value),
        )

    # Drafts and writes --------------------------------------------------------------

    def draft_for(self, repo: str, number: int) -> tuple[str, int] | None:
        rows = self._rows(
            "SELECT shadow_repo, shadow_number FROM drafts WHERE repo = ? AND number = ?",
            (repo, number),
        )
        return (rows[0]["shadow_repo"], rows[0]["shadow_number"]) if rows else None

    def draft_by_shadow(self, shadow_repo: str, shadow_number: int) -> tuple[str, int] | None:
        rows = self._rows(
            "SELECT repo, number FROM drafts WHERE shadow_repo = ? AND shadow_number = ?",
            (shadow_repo, shadow_number),
        )
        return (rows[0]["repo"], rows[0]["number"]) if rows else None

    def start_draft_opening(self, job: Job, now: datetime) -> None:
        """Note that ``job`` is about to open its issue's Draft issue in the shadow
        repository: until ``record_draft_post`` records it, it may exist there unrecorded."""
        self._exec(
            "INSERT INTO draft_openings (repo, number, job_id, started_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (repo, number) DO UPDATE SET job_id = excluded.job_id,"
            " started_at = excluded.started_at",
            (job.repo, job.number, job.id, _ts(now)),
        )

    def draft_opening(self, repo: str, number: int) -> int | None:
        """The job whose opening of the issue's Draft issue is not recorded yet (0 if
        unknown); ``None`` when no opening is pending."""
        rows = self._rows(
            "SELECT job_id FROM draft_openings WHERE repo = ? AND number = ?", (repo, number)
        )
        return int(rows[0]["job_id"]) if rows else None

    def record_opening_post(
        self, repo: str, number: int, shadow: tuple[str, int], posted_at: datetime
    ) -> None:
        """Record the Draft issue a pending opening left in the shadow repository as the
        opening job's post, opened on GitHub at ``posted_at``; the writes it shows are not
        known."""
        with self.transaction():
            [opening] = self._rows(
                "SELECT job_id FROM draft_openings WHERE repo = ? AND number = ?",
                (repo, number),
            )
            self._conn().execute(
                "INSERT OR IGNORE INTO drafts (repo, number, shadow_repo, shadow_number,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (repo, number, shadow[0], shadow[1], _ts(posted_at)),
            )
            self._conn().execute(
                "INSERT INTO draft_posts (repo, number, job_id, shadow_comment_id, created_at)"
                " VALUES (?, ?, ?, NULL, ?)",
                (repo, number, opening["job_id"], _ts(posted_at)),
            )
            self._conn().execute(
                "DELETE FROM draft_openings WHERE repo = ? AND number = ?", (repo, number)
            )

    def record_draft_post(
        self,
        job: Job,
        shadow: tuple[str, int],
        shadow_comment_id: int | None,
        writes: list[tuple[str, dict[str, Any], WriteDisposition]],
        now: datetime,
        posted_at: datetime,
    ) -> int:
        """Record a Draft post GitHub made at ``posted_at`` and the writes it shows; the
        first post creates the Draft."""
        with self.transaction():
            self._conn().execute(
                "INSERT OR IGNORE INTO drafts (repo, number, shadow_repo, shadow_number,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (job.repo, job.number, shadow[0], shadow[1], _ts(now)),
            )
            self._conn().execute(
                "DELETE FROM draft_openings WHERE repo = ? AND number = ?",
                (job.repo, job.number),
            )
            post_id = int(
                self._conn()
                .execute(
                    "INSERT INTO draft_posts (repo, number, job_id, shadow_comment_id,"
                    " created_at) VALUES (?, ?, ?, ?, ?)",
                    (job.repo, job.number, job.id, shadow_comment_id, _ts(posted_at)),
                )
                .lastrowid
                or 0
            )
            for op, payload, disposition in writes:
                self.record_write(
                    job.id, job.repo, job.number, op, payload, disposition, now, post_id
                )
            return post_id

    def record_write(
        self,
        job_id: int,
        repo: str,
        number: int,
        op: str,
        payload: dict[str, Any],
        disposition: WriteDisposition,
        now: datetime,
        draft_post_id: int | None = None,
    ) -> None:
        self._exec(
            "INSERT INTO writes (job_id, repo, number, op, payload, disposition,"
            " draft_post_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                repo,
                number,
                op,
                json.dumps(payload),
                disposition.value,
                draft_post_id,
                _ts(now),
            ),
        )

    def note_label_additions(self, job_id: int, labels: list[str]) -> list[str]:
        """Note, before the request, the labels ``job_id`` is about to add to its issue
        because the issue lacks them: if GitHub applies the request but its answer is lost,
        the retried write still knows they are kibitzbot's. Returns the labels not noted
        before."""
        with self.transaction():
            return [
                label
                for label in labels
                if self._conn()
                .execute(
                    "INSERT OR IGNORE INTO label_additions (job_id, label) VALUES (?, ?)",
                    (job_id, label),
                )
                .rowcount
            ]

    def forget_label_additions(self, job_id: int, labels: list[str]) -> None:
        """Drop noted labels whose addition GitHub refused: the request did not apply."""
        with self.transaction():
            for label in labels:
                self._conn().execute(
                    "DELETE FROM label_additions WHERE job_id = ? AND label = ?",
                    (job_id, label),
                )

    def label_additions(self, job_id: int) -> set[str]:
        """The labels ``note_label_additions`` noted for the job, casefolded."""
        rows = self._rows("SELECT label FROM label_additions WHERE job_id = ?", (job_id,))
        return {r["label"].casefold() for r in rows}

    def executed_ops(self, repo: str, number: int, job_id: int) -> set[str]:
        """Operations already executed for the job, plus a reaction from any earlier job:
        the issue gets its reaction once."""
        rows = self._rows(
            "SELECT DISTINCT op FROM writes WHERE repo = ? AND number = ? AND disposition = ?"
            " AND (job_id = ? OR op = 'reaction')",
            (repo, number, WriteDisposition.EXECUTED.value, job_id),
        )
        return {r["op"] for r in rows}

    def start_close(self, repo: str, number: int, job_id: int, now: datetime) -> None:
        """Note that job ``job_id`` is about to close the issue: until ``settle_close``
        clears the note, GitHub may have closed it without kibitzbot learning so."""
        self._exec(
            "INSERT OR IGNORE INTO close_attempts (repo, number, job_id, started_at)"
            " VALUES (?, ?, ?, ?)",
            (repo, number, job_id, _ts(now)),
        )

    def settle_close(self, repo: str, number: int) -> None:
        """The close ``start_close`` noted has a known outcome: recorded as executed, or
        refused by GitHub."""
        self._exec("DELETE FROM close_attempts WHERE repo = ? AND number = ?", (repo, number))

    def bot_closed(self, repo: str, number: int) -> bool:
        """Whether kibitzbot has ever closed the issue, or may have: a close it sent with no
        known outcome counts."""
        return bool(
            self._rows(
                "SELECT 1 FROM writes WHERE repo = ? AND number = ? AND op = 'close'"
                " AND disposition = ?"
                " UNION ALL SELECT 1 FROM close_attempts WHERE repo = ? AND number = ?",
                (repo, number, WriteDisposition.EXECUTED.value, repo, number),
            )
        )

    def writes_for(self, repo: str, number: int) -> list[tuple[str, dict[str, Any], str]]:
        return [
            (r["op"], json.loads(r["payload"]), r["disposition"])
            for r in self._rows(
                "SELECT * FROM writes WHERE repo = ? AND number = ? ORDER BY id", (repo, number)
            )
        ]

    def record_review(
        self,
        comment_id: int,
        repo: str,
        number: int,
        reviewer: str,
        decision: ReviewDecision,
        made_at: datetime,
    ) -> bool:
        """Attach a review to the Draft post it answers: the latest post GitHub made before
        ``made_at``, when the operator made the review comment, however late its webhook is
        handled. Within the same second (GitHub's precision) a comment post counts only if
        its id is lower than the review's. ``False`` if already recorded or no post was
        there yet."""
        with self.transaction():
            made = _ts(made_at)
            post = self._rows(
                "SELECT id FROM draft_posts WHERE repo = ? AND number = ? AND (created_at < ?"
                " OR (created_at = ? AND (shadow_comment_id IS NULL OR shadow_comment_id < ?)))"
                " ORDER BY id DESC LIMIT 1",
                (repo, number, made, made, comment_id),
            )
            if not post:
                return False
            cur = self._conn().execute(
                "INSERT OR IGNORE INTO reviews (comment_id, repo, number, draft_post_id,"
                " reviewer, decision, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (comment_id, repo, number, post[0]["id"], reviewer, decision.value, _ts(made_at)),
            )
            return cur.rowcount == 1

    def drafts(self) -> list[DraftRow]:
        result = []
        for r in self._rows("SELECT * FROM drafts ORDER BY created_at, repo, number"):
            posts = self._rows(
                "SELECT id FROM draft_posts WHERE repo = ? AND number = ? ORDER BY id",
                (r["repo"], r["number"]),
            )
            review = self._rows(
                "SELECT decision FROM reviews WHERE draft_post_id = ? ORDER BY created_at DESC,"
                " comment_id DESC LIMIT 1",
                (posts[-1]["id"],),
            )
            result.append(
                DraftRow(
                    r["repo"],
                    r["number"],
                    r["shadow_repo"],
                    r["shadow_number"],
                    len(posts),
                    ReviewDecision(review[0]["decision"]) if review else None,
                )
            )
        return result

    # Rate counters ------------------------------------------------------------------

    def count_triggers(self, actor: str, since: datetime) -> int:
        """Accepted triggers by ``actor`` after ``since``, across every repository."""
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM trigger_log WHERE actor = ? AND at > ? AND accepted = 1",
            (actor, _ts(since)),
        )
        return int(rows[0]["n"])

    def log_trigger(self, repo: str, actor: str, at: datetime, *, accepted: bool) -> None:
        self._exec(
            "INSERT INTO trigger_log (repo, actor, at, accepted) VALUES (?, ?, ?, ?)",
            (repo, actor, _ts(at), int(accepted)),
        )

    # Follow-up events and merge windows --------------------------------------------

    def add_follow_up_event(
        self,
        repo: str,
        number: int,
        delivery_id: str,
        kind: str,
        actor: str,
        association: str,
        reporter: str,
        comment_id: int,
        body: str,
        at: datetime,
        status: FollowUpStatus,
        note: str | None = None,
    ) -> int:
        cur = self._exec(
            "INSERT INTO follow_up_events (repo, number, delivery_id, kind, actor, association,"
            " reporter, comment_id, body, at, status, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                repo,
                number,
                delivery_id,
                kind,
                actor,
                association,
                reporter,
                comment_id,
                body,
                _ts(at),
                status.value,
                note,
            ),
        )
        return int(cur.lastrowid or 0)

    def follow_up_events(
        self, repo: str, number: int, status: FollowUpStatus | None = None
    ) -> list[FollowUpEvent]:
        sql = "SELECT * FROM follow_up_events WHERE repo = ? AND number = ?"
        params: tuple[Any, ...] = (repo, number)
        if status is not None:
            sql += " AND status = ?"
            params += (status.value,)
        return [_follow_up_event(r) for r in self._rows(sql + " ORDER BY id", params)]

    def follow_up_batch(self, job_id: int) -> list[FollowUpEvent]:
        """The events released to the Follow-up job, oldest first."""
        rows = self._rows(
            "SELECT * FROM follow_up_events WHERE job_id = ? AND status = ? ORDER BY id",
            (job_id, FollowUpStatus.BATCHED.value),
        )
        return [_follow_up_event(r) for r in rows]

    def mark_follow_up_events(
        self,
        ids: list[int],
        status: FollowUpStatus,
        *,
        job_id: int | None = None,
        note: str | None = None,
    ) -> None:
        with self.transaction():
            for event_id in ids:
                self._conn().execute(
                    "UPDATE follow_up_events SET status = ?, job_id = ?, note = ? WHERE id = ?",
                    (status.value, job_id, note, event_id),
                )

    def set_window(self, repo: str, number: int, due_at: datetime) -> None:
        """Open the issue's merge window, or move its end to ``due_at``."""
        self._exec(
            "INSERT INTO follow_up_windows (repo, number, due_at) VALUES (?, ?, ?)"
            " ON CONFLICT (repo, number) DO UPDATE SET due_at = excluded.due_at",
            (repo, number, _ts(due_at)),
        )

    def window(self, repo: str, number: int) -> datetime | None:
        rows = self._rows(
            "SELECT due_at FROM follow_up_windows WHERE repo = ? AND number = ?", (repo, number)
        )
        return _dt(rows[0]["due_at"]) if rows else None

    def due_windows(self, now: datetime) -> list[tuple[str, int]]:
        """Issues whose merge window has ended, the earliest end first."""
        rows = self._rows(
            "SELECT repo, number FROM follow_up_windows WHERE due_at <= ? ORDER BY due_at",
            (_ts(now),),
        )
        return [(r["repo"], r["number"]) for r in rows]

    def close_window(self, repo: str, number: int) -> None:
        self._exec("DELETE FROM follow_up_windows WHERE repo = ? AND number = ?", (repo, number))

    # Quota --------------------------------------------------------------------------

    def record_quota_reading(self, at: datetime, reading: QuotaReading) -> None:
        buckets = [
            {
                "id": b.id,
                "remaining_fraction": b.remaining_fraction,
                "reset_time": _ts(b.reset_time),
            }
            for b in reading.buckets
        ]
        self._exec(
            "INSERT INTO quota_readings (at, error_kind, buckets) VALUES (?, ?, ?)",
            (
                _ts(at),
                reading.error_kind.value if reading.error_kind else None,
                json.dumps(buckets),
            ),
        )

    def latest_quota_reading(self) -> TimedReading | None:
        rows = self._rows("SELECT * FROM quota_readings ORDER BY id DESC LIMIT 1")
        if not rows:
            return None
        r = rows[0]
        buckets = tuple(
            QuotaBucket(b["id"], b["remaining_fraction"], _dt(b["reset_time"]))
            for b in json.loads(r["buckets"])
        )
        error_kind = ErrorKind(r["error_kind"]) if r["error_kind"] else None
        return TimedReading(_dt(r["at"]), QuotaReading(buckets, error_kind))

    def add_quota_sample(
        self, run_type: RunType, pool: Pool, delta: float, job_id: int, at: datetime
    ) -> None:
        self._exec(
            "INSERT INTO quota_samples (run_type, pool, delta, job_id, at) VALUES (?, ?, ?, ?, ?)",
            (run_type.value, pool.value, delta, job_id, _ts(at)),
        )

    def quota_samples(self, run_type: RunType, pool: Pool, limit: int) -> list[float]:
        """The newest ``limit`` samples of ``run_type`` for ``pool``, oldest first."""
        rows = self._rows(
            "SELECT delta FROM quota_samples WHERE run_type = ? AND pool = ?"
            " ORDER BY id DESC LIMIT ?",
            (run_type.value, pool.value, limit),
        )
        return [r["delta"] for r in reversed(rows)]

    # Queue pause --------------------------------------------------------------------

    def pause(self) -> Pause | None:
        rows = self._rows("SELECT * FROM queue_pause WHERE id = 1")
        if not rows:
            return None
        r = rows[0]
        until = _dt(r["until"]) if r["until"] else None
        return Pause(PauseReason(r["reason"]), r["detail"], _dt(r["since"]), until)

    def set_pause(self, pause: Pause) -> None:
        self._exec(
            "INSERT INTO queue_pause (id, reason, detail, since, until) VALUES (1, ?, ?, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET reason = excluded.reason,"
            " detail = excluded.detail, since = excluded.since, until = excluded.until",
            (
                pause.reason.value,
                pause.detail,
                _ts(pause.since),
                _ts(pause.until) if pause.until else None,
            ),
        )

    def clear_pause(self) -> None:
        self._exec("DELETE FROM queue_pause")

    # Replay -------------------------------------------------------------------------

    def save_replay_sample(self, sample: ReplaySample) -> None:
        """Store the issue's sample as just selected for its profile (``sample.candidate``),
        replacing that profile's earlier selection; other profiles' selections stay."""
        self._exec(
            "INSERT OR REPLACE INTO replay_samples (repo, number, candidate, title, body,"
            " author, created_at, labels, filed_labels, fix_pr, merge_commit, pre_fix_commit,"
            " pr_commits, excluded, selected_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sample.repo,
                sample.number,
                sample.candidate,
                sample.title,
                sample.body,
                sample.author,
                _ts(sample.created_at),
                json.dumps(sample.labels),
                json.dumps(sample.filed_labels),
                sample.fix_pr,
                sample.merge_commit,
                sample.pre_fix_commit,
                json.dumps(sample.pr_commits),
                sample.excluded,
                _ts(sample.selected_at),
            ),
        )

    def replay_sample(self, repo: str, number: int, candidate: str = "") -> ReplaySample | None:
        """The issue's sample for the deployed profile, or for the candidate ``candidate``
        (a ``CandidateSnapshot.key``)."""
        rows = self._rows(
            "SELECT * FROM replay_samples WHERE repo = ? AND number = ? AND candidate = ?",
            (repo, number, candidate),
        )
        return _sample(rows[0]) if rows else None

    def replay_samples(self, repo: str | None = None, candidate: str = "") -> list[ReplaySample]:
        """Every sample (of ``repo``) selected for the deployed profile, or for the candidate
        ``candidate``, by repository and number."""
        if repo is None:
            rows = self._rows(
                "SELECT * FROM replay_samples WHERE candidate = ? ORDER BY repo, number",
                (candidate,),
            )
        else:
            rows = self._rows(
                "SELECT * FROM replay_samples WHERE repo = ? AND candidate = ? ORDER BY number",
                (repo, candidate),
            )
        return [_sample(r) for r in rows]

    def replay_candidates(self, repo: str | None = None) -> list[tuple[str, str]]:
        """The candidate profiles with samples (of ``repo``): ``(repository, key)`` pairs by
        repository, each repository's in the order they first selected a sample."""
        rows = self._rows(
            "SELECT repo, candidate FROM replay_samples"
            " WHERE candidate != '' AND (? IS NULL OR repo = ?)"
            " GROUP BY repo, candidate ORDER BY repo, MIN(selected_at), candidate",
            (repo, repo),
        )
        return [(r["repo"], r["candidate"]) for r in rows]

    def enqueue_replay(
        self,
        kind: JobKind,
        repo: str,
        number: int,
        commit: str,
        now: datetime,
        candidate: CandidateSnapshot | None = None,
    ) -> int:
        """Queue a Replay job of ``kind`` on ``commit`` in the Replay lane, gated as the run
        type of the same name, to run with the deployed profile or with ``candidate``. Only
        jobs of that same profile count: an unfinished one for the issue on ``commit`` is
        reused (a queued candidate job takes ``candidate``'s directory); one still queued on
        another commit (an earlier selection's fix) is finished as superseded, and one
        running on another commit is left to end on its own."""
        if not kind.is_replay:
            raise ValueError(f"{kind} is not a Replay job kind")
        key = candidate.key if candidate is not None else ""
        with self.transaction():
            for job in self.replay_jobs(repo, number, key):
                if job.kind is not kind or job.status is JobStatus.DONE:
                    continue
                if self.replay_job(job.id).commit == commit:
                    if candidate is not None and job.status is JobStatus.QUEUED:
                        self._conn().execute(
                            "UPDATE replay_jobs SET candidate_dir = ? WHERE job_id = ?",
                            (candidate.directory, job.id),
                        )
                    return job.id
                if job.status is JobStatus.QUEUED:
                    self.finish_job(job.id, f"superseded: selected again at {commit}", now)
            cur = self._conn().execute(
                "INSERT INTO jobs (lane, lane_rank, priority, kind, repo, number, source,"
                " status, run_type, enqueued_at) VALUES (?, ?, 0, ?, ?, ?, 'replay', ?, ?, ?)",
                (
                    Lane.REPLAY.value,
                    Lane.REPLAY.rank,
                    kind.value,
                    repo,
                    number,
                    JobStatus.QUEUED.value,
                    RunType(kind.value).value,
                    _ts(now),
                ),
            )
            job_id = int(cur.lastrowid or 0)
            self._conn().execute(
                "INSERT INTO replay_jobs (job_id, commit_id, candidate, candidate_profile,"
                " candidate_profile_digest, candidate_dir, candidate_image_digest)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    commit,
                    key,
                    candidate.profile if candidate else None,
                    candidate.profile_digest if candidate else None,
                    candidate.directory if candidate else None,
                    candidate.image_digest if candidate else None,
                ),
            )
            return job_id

    def replay_job(self, job_id: int) -> ReplayJobRow:
        r = self._rows("SELECT * FROM replay_jobs WHERE job_id = ?", (job_id,))[0]
        return ReplayJobRow(
            job_id=r["job_id"],
            commit=r["commit_id"],
            source=r["source"],
            clone_facts=json.loads(r["clone_facts"]) if r["clone_facts"] else None,
            conversation_id=r["conversation_id"],
            cumulative=_usage(r["cumulative"]),
            candidate=_candidate(r),
        )

    def unfinished_candidates(self) -> list[CandidateSnapshot]:
        """The candidate profiles of queued and running Replay jobs."""
        rows = self._rows(
            "SELECT replay_jobs.* FROM replay_jobs JOIN jobs ON jobs.id = replay_jobs.job_id"
            " WHERE jobs.status != ? AND replay_jobs.candidate != '' ORDER BY jobs.id",
            (JobStatus.DONE.value,),
        )
        return [c for c in map(_candidate, rows) if c is not None]

    def set_replay_source(self, job_id: int, source: str, facts: dict[str, Any]) -> None:
        self._exec(
            "UPDATE replay_jobs SET source = ?, clone_facts = ? WHERE job_id = ?",
            (source, json.dumps(facts), job_id),
        )

    def save_replay_session(
        self, job_id: int, conversation_id: str, cumulative: SessionUsage | None
    ) -> None:
        self._exec(
            "UPDATE replay_jobs SET conversation_id = ?, cumulative = ? WHERE job_id = ?",
            (conversation_id, _json(cumulative), job_id),
        )

    def replay_jobs(self, repo: str, number: int, candidate: str = "") -> list[Job]:
        """The issue's Replay jobs of both kinds with the deployed profile, or with the
        candidate ``candidate`` (a ``CandidateSnapshot.key``), oldest first."""
        return [
            _job(r)
            for r in self._rows(
                "SELECT jobs.* FROM jobs JOIN replay_jobs ON replay_jobs.job_id = jobs.id"
                " WHERE jobs.repo = ? AND jobs.number = ? AND jobs.kind IN (?, ?)"
                " AND replay_jobs.candidate = ? ORDER BY jobs.id",
                (
                    repo,
                    number,
                    JobKind.REPLAY_PRE_FIX.value,
                    JobKind.REPLAY_POST_FIX.value,
                    candidate,
                ),
            )
        ]

    def runs_of(self, job_id: int) -> list[RunRow]:
        """Every phase run of the job, failed ones included, in order."""
        return [
            _run(r)
            for r in self._rows("SELECT * FROM runs WHERE job_id = ? ORDER BY id", (job_id,))
        ]


def _ts(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.isoformat()


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _default_run_type(lane: Lane) -> RunType:
    return RunType.REPLAY_PRE_FIX if lane is Lane.REPLAY else RunType.TRIAGE


def _json(usage: SessionUsage | None) -> str | None:
    return None if usage is None else json.dumps(dataclasses.asdict(usage))


def _usage(text: str | None) -> SessionUsage | None:
    if text is None:
        return None
    data = json.loads(text)
    return SessionUsage(
        usage=TokenUsage(**data["usage"]),
        duration_seconds=data["duration_seconds"],
        num_turns=data["num_turns"],
    )


def _issue(r: sqlite3.Row) -> IssueRecord:
    return IssueRecord(
        repo=r["repo"],
        number=r["number"],
        state=IssueState(r["state"]),
        conversation_id=r["conversation_id"],
        cumulative=_usage(r["cumulative"]),
        no_close=bool(r["no_close"]),
        last_error=r["last_error"],
        updated_at=_dt(r["updated_at"]),
        classification=r["classification"],
        recorded_context=tuple(json.loads(r["recorded_context"] or "[]")),
        closed_at=_dt(r["closed_at"]) if r["closed_at"] else None,
        reopen_comment=r["reopen_comment"] or 0,
        closed_as_duplicate_of=r["closed_as_duplicate_of"] or 0,
    )


def _follow_up_event(r: sqlite3.Row) -> FollowUpEvent:
    return FollowUpEvent(
        id=r["id"],
        repo=r["repo"],
        number=r["number"],
        kind=r["kind"],
        actor=r["actor"],
        association=r["association"],
        reporter=r["reporter"],
        comment_id=r["comment_id"],
        body=r["body"],
        at=_dt(r["at"]),
        status=FollowUpStatus(r["status"]),
        job_id=r["job_id"],
        note=r["note"],
    )


def _job(r: sqlite3.Row) -> Job:
    return Job(
        id=r["id"],
        lane=Lane(r["lane"]),
        kind=JobKind(r["kind"]),
        repo=r["repo"],
        number=r["number"],
        source=r["source"],
        status=JobStatus(r["status"]),
        run_type=RunType(r["run_type"]) if r["run_type"] else _default_run_type(Lane(r["lane"])),
        attempts=r["attempts"],
        enqueued_at=_dt(r["enqueued_at"]),
        result=r["result"],
        priority=r["priority"],
        pinned_source=r["pinned_source"],
        pinned_commit=r["pinned_commit"],
    )


def _run(r: sqlite3.Row) -> RunRow:
    return RunRow(
        id=r["id"],
        job_id=r["job_id"],
        phase=Phase(r["phase"]),
        error_kind=ErrorKind(r["error_kind"]) if r["error_kind"] else None,
        audit=AuditStatus(r["audit"]) if r["audit"] else None,
        verdict=json.loads(r["verdict"]) if r["verdict"] else None,
        note=r["note"],
        exec_log_ref=r["exec_log_ref"],
    )


def _sample(r: sqlite3.Row) -> ReplaySample:
    return ReplaySample(
        repo=r["repo"],
        number=r["number"],
        title=r["title"],
        body=r["body"],
        author=r["author"],
        created_at=_dt(r["created_at"]),
        labels=tuple(json.loads(r["labels"])),
        filed_labels=tuple(json.loads(r["filed_labels"])),
        fix_pr=r["fix_pr"],
        merge_commit=r["merge_commit"],
        pre_fix_commit=r["pre_fix_commit"],
        pr_commits=tuple(
            (commit, shortest) for commit, shortest in json.loads(r["pr_commits"] or "[]")
        ),
        excluded=r["excluded"],
        selected_at=_dt(r["selected_at"]),
        candidate=r["candidate"],
    )


def _candidate(r: sqlite3.Row) -> CandidateSnapshot | None:
    if not r["candidate"]:
        return None
    return CandidateSnapshot(
        profile=r["candidate_profile"],
        profile_digest=r["candidate_profile_digest"],
        directory=r["candidate_dir"],
        image_digest=r["candidate_image_digest"],
    )
