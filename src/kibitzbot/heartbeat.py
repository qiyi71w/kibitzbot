"""Service health and the Uptime Kuma push monitor.

The service is down for exactly three reasons, each sent to Kuma with its reason: the
Harness login has expired, a quota pool is exhausted (both pause the queue, see
``kibitzbot.quota_guard``), or the oldest unprocessed live event has waited longer than
``BACKLOG_LIMIT``. Otherwise it is up, whether or not the queue is empty. A dead process
shows as missing heartbeats.

The push URL is a secret: it is read from its own file and never logged; push errors are
logged by type or status only. Every message sent passes the pre-write secret scan
(``kibitzbot.secret_scan.redact``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from kibitzbot.alerts import Alert, AlertKind
from kibitzbot.config import ConfigError
from kibitzbot.quota_guard import pause_text
from kibitzbot.secret_scan import redact
from kibitzbot.store import Job, JobStatus, Lane, Store

log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = timedelta(minutes=5)
BACKLOG_LIMIT = timedelta(hours=2)
_MESSAGE_LIMIT = 500


@dataclass(frozen=True, slots=True)
class Health:
    reasons: tuple[str, ...]
    """Why the service is down; empty when it is up."""

    @property
    def up(self) -> bool:
        return not self.reasons

    @property
    def message(self) -> str:
        return "; ".join(self.reasons) if self.reasons else "OK"


def queue_health(store: Store, now: datetime, gate_allows: Callable[[Job], bool]) -> Health:
    """Health from the queue pause and the live backlog.

    Unprocessed live events are stored deliveries not yet routed and unfinished live jobs;
    a queued job the Quota reserve gate is holding is deferred on purpose and not counted.
    """
    reasons = []
    pause = store.pause()
    if pause is not None:
        reasons.append(pause_text(pause))
    waiting = [
        job.enqueued_at
        for job in store.unfinished_jobs(Lane.LIVE)
        if job.status is JobStatus.RUNNING or gate_allows(job)
    ]
    pending = store.oldest_pending_event()
    if pending is not None:
        waiting.append(pending)
    oldest = min(waiting, default=None)
    if oldest is not None and now - oldest > BACKLOG_LIMIT:
        reasons.append(
            f"queue backlog: the oldest unprocessed live event has waited {_span(now - oldest)}"
        )
    return Health(tuple(reasons))


def _span(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m"


def load_push_url(path: Path) -> str:
    """The Kuma push URL from its file, which only its owner may read (mode 600)."""
    try:
        mode = path.stat().st_mode
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"cannot read the Kuma push URL file {path}: {exc.strerror}") from None
    if mode & 0o077:
        raise ConfigError(f"{path}: the Kuma push URL file must be readable by its owner only")
    try:
        url = httpx.URL(text)
    except httpx.InvalidURL:
        url = None
    if url is None or url.scheme not in ("http", "https") or not url.host:
        raise ConfigError(f"{path}: not an http(s) URL")
    return text


class _RedactSecrets(logging.Filter):
    """Keeps the push URL out of httpx's request log lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean = redact(message)
        if clean != message:
            record.msg, record.args = clean, ()
        return True


_HTTPX_LOG = logging.getLogger("httpx")


class KumaPush:
    """Client of one Kuma push monitor."""

    def __init__(
        self, url: str, *, transport: httpx.BaseTransport | None = None, timeout: float = 10.0
    ) -> None:
        self._url = httpx.URL(url).copy_with(query=None)
        self._transport = transport
        self._timeout = timeout
        if not any(isinstance(f, _RedactSecrets) for f in _HTTPX_LOG.filters):
            _HTTPX_LOG.addFilter(_RedactSecrets())

    def push(self, up: bool, message: str) -> bool:
        """Send one heartbeat; ``False`` (logged without the URL) when Kuma did not take it."""
        params = {
            "status": "up" if up else "down",
            "msg": redact(message)[:_MESSAGE_LIMIT],
            "ping": "",
        }
        try:
            with httpx.Client(transport=self._transport, timeout=self._timeout) as client:
                response = client.get(self._url, params=params)
        except httpx.HTTPError as exc:
            log.warning("heartbeat push failed: %s", type(exc).__name__)
            return False
        if response.status_code != 200:
            log.warning("heartbeat push failed: HTTP %d", response.status_code)
            return False
        return True


class KumaAlerter:
    """Alert channel: logs every alert and pushes ``down`` at once for a pause.

    Blocked writes are logged only; Kuma's down conditions are those of ``queue_health``.
    """

    DOWN_KINDS = frozenset({AlertKind.LOGIN_EXPIRED, AlertKind.QUOTA_EXHAUSTED})

    def __init__(self, push: KumaPush) -> None:
        self._push = push

    def alert(self, alert: Alert) -> None:
        log.error("alert %s: %s", alert.kind.value, alert.reason)
        if alert.kind in self.DOWN_KINDS:
            self._push.push(False, alert.reason)
