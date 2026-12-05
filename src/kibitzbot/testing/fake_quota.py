"""Quota fake: a ``QuotaReader`` returning scripted ``agy usage --json`` readings.

``FakeQuotaReader(reading)`` returns ``reading`` on every read; ``then(...)`` queues
readings returned first, one per read. ``reads`` counts the reads. ``quota_reading``
builds a successful reading of both Gemini pools and ``login_required`` the reading of an
expired login.
"""

from __future__ import annotations

from datetime import datetime

from kibitzbot.harness.agy import QuotaBucket, QuotaReading
from kibitzbot.phases import ErrorKind
from kibitzbot.quota import Pool


def quota_reading(
    weekly: float, five_hour: float, *, weekly_reset: datetime, five_hour_reset: datetime
) -> QuotaReading:
    return QuotaReading(
        (
            QuotaBucket(Pool.WEEKLY.value, weekly, weekly_reset),
            QuotaBucket(Pool.FIVE_HOUR.value, five_hour, five_hour_reset),
            QuotaBucket("3p-weekly", 1.0, weekly_reset),
        ),
        None,
    )


def login_required() -> QuotaReading:
    return QuotaReading((), ErrorKind.AUTH_FAILED)


class FakeQuotaReader:
    def __init__(self, reading: QuotaReading) -> None:
        self.reading = reading
        self._queued: list[QuotaReading] = []
        self.reads = 0

    def then(self, *readings: QuotaReading) -> None:
        self._queued.extend(readings)

    def read_quota(self) -> QuotaReading:
        self.reads += 1
        return self._queued.pop(0) if self._queued else self.reading
