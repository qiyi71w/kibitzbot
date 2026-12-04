"""Operator alerts: the interface every alert source and alert channel shares.

An ``Alert`` never carries a secret: its reason is redacted by the pre-write secret scan
when the alert is built, so a channel may send the reason as it is. ``RecordingAlerter``
logs alerts and keeps them in memory; it is the channel when no other is configured.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from kibitzbot.secret_scan import redact

log = logging.getLogger(__name__)


class AlertKind(StrEnum):
    WRITES_BLOCKED = "writes_blocked"
    """The pre-write secret scan blocked a run's writes."""
    LOGIN_EXPIRED = "login_expired"
    """The Harness login has expired: the queue is paused."""
    QUOTA_EXHAUSTED = "quota_exhausted"
    """A quota pool is exhausted: the queue is paused until it resets."""


@dataclass(frozen=True, slots=True)
class Alert:
    kind: AlertKind
    reason: str
    """Why the alert fired; redacted on construction."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", redact(self.reason))


class Alerter(Protocol):
    def alert(self, alert: Alert) -> None: ...


class RecordingAlerter:
    """Logs each alert and keeps it in ``alerts``."""

    def __init__(self) -> None:
        self.alerts: list[Alert] = []

    def alert(self, alert: Alert) -> None:
        self.alerts.append(alert)
        log.error("alert %s: %s", alert.kind.value, alert.reason)
