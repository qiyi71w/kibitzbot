"""Retention of run data kibitzbot keeps on disk.

- agy conversation files of a live issue (its directory in the session store) are deleted
  ``session_after_close`` after the issue was closed, unless it was reopened since; its
  stored conversation is forgotten, so a later event triages it again from scratch.
- agy logs (``agy.log`` in each run record; they hold the account e-mail) are deleted
  ``agy_logs`` after they were written.
- The MCP execution record and the rest of each run record stay with the run record.

Only paths inside the configured session store and run records directory are touched:
an issue directory is derived from the issue's repository and number and must resolve
inside the session store, and only files named ``agy.log`` directly in a run record
directory are deleted.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from kibitzbot.runtime.environment import session_key
from kibitzbot.store import Store

log = logging.getLogger(__name__)

AGY_LOG_NAME = "agy.log"


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    session_after_close: timedelta = timedelta(days=30)
    agy_logs: timedelta = timedelta(days=14)


@dataclass(frozen=True, slots=True)
class SweepResult:
    sessions: tuple[str, ...] = ()
    """``owner/name#number`` of issues whose conversation files were deleted."""
    agy_logs: int = 0


@dataclass
class RetentionSweeper:
    sessions: Path
    """The session store root."""
    records: Path
    """The run records root: one directory per run."""
    policy: RetentionPolicy = field(default_factory=RetentionPolicy)
    remove: Callable[[Path], None] = shutil.rmtree
    """Deletes one directory tree; the session files belong to the container user, so the
    service passes the run environment's remover."""

    def sweep(self, store: Store, now: datetime) -> SweepResult:
        sessions: list[str] = []
        root = self.sessions.resolve()
        for record in store.closed_before(now - self.policy.session_after_close):
            path = self.sessions / session_key("live", record.repo, record.number)
            resolved = path.resolve()
            if not resolved.is_relative_to(root) or resolved == root:
                log.error(
                    "session directory of %s#%s is outside the store", record.repo, record.number
                )
                continue
            if path.exists():
                self.remove(path)
                sessions.append(f"{record.repo}#{record.number}")
            if record.conversation_id is not None:
                store.reset_session(record.repo, record.number)
        logs = 0
        cutoff = (now - self.policy.agy_logs).timestamp()
        if self.records.is_dir():
            for run in self.records.iterdir():
                agy_log = run / AGY_LOG_NAME
                if run.is_symlink() or agy_log.is_symlink() or not agy_log.is_file():
                    continue
                if agy_log.stat().st_mtime <= cutoff:
                    agy_log.unlink()
                    logs += 1
        if sessions or logs:
            log.info("retention: removed %d conversation(s), %d agy log(s)", len(sessions), logs)
        return SweepResult(tuple(sessions), logs)
