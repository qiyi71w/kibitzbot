"""Quota and login state of the Harness account as the run queue sees it.

``QuotaGuard`` takes every quota reading: periodically (``READ_INTERVAL``, for ``status``
and the heartbeat), right before each run (also the input of the Quota reserve gate),
right after each run (for the run type's ``c``) and right after a failed phase. Every
reading is stored, and every reading can pause or resume the queue:

- a login failure (``agy usage`` asks to sign in) pauses it until a reading at least one
  read interval later succeeds;
- a Gemini pool at 0 pauses it until that pool's reset time has passed and a reading shows
  no pool at 0.

A failed phase reported by the workflow pauses it too: ``auth_failed`` like a login
failure, ``quota_exhausted`` until the earliest pool reset. A paused queue starts no job;
jobs stay queued with their sessions and resume by themselves once the pause clears. The
minimum hold keeps a run that fails at once from being retried in a tight loop. Entering a
pause raises an alert.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta

from kibitzbot.alerts import Alert, Alerter, AlertKind
from kibitzbot.harness.agy import QuotaBucket, QuotaReading
from kibitzbot.phases import ErrorKind
from kibitzbot.quota import (
    C_WINDOW,
    COLD_START_C,
    GateDecision,
    Pool,
    QuotaReader,
    RunType,
    consumption_sample,
    exhausted,
    gate,
    pools,
    rolling_c,
)
from kibitzbot.store import Job, Pause, PauseReason, Store, TimedReading

log = logging.getLogger(__name__)

READ_INTERVAL = timedelta(minutes=5)

_ALERT_KIND = {
    PauseReason.LOGIN: AlertKind.LOGIN_EXPIRED,
    PauseReason.QUOTA: AlertKind.QUOTA_EXHAUSTED,
}
_LABEL = {PauseReason.LOGIN: "login expired", PauseReason.QUOTA: "quota exhausted"}


def when(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def describe_exhausted(buckets: Mapping[Pool, QuotaBucket]) -> str:
    """E.g. ``gemini-5h at 0% (resets 2026-12-04 02:36 UTC)``."""
    return ", ".join(f"{p.value} at 0% (resets {when(b.reset_time)})" for p, b in buckets.items())


def pause_text(pause: Pause) -> str:
    """The pause as a heartbeat or status reason."""
    text = f"{_LABEL[pause.reason]} since {when(pause.since)}: {pause.detail}"
    if pause.reason is PauseReason.QUOTA and pause.until is not None:
        text += f"; waiting until {when(pause.until)}"
    return text


def consumption(store: Store, run_type: RunType) -> dict[Pool, float]:
    """``c`` of a gated run type per pool: rolling mean of its samples, or the cold start."""
    cold = COLD_START_C[run_type]
    return {
        pool: rolling_c(store.quota_samples(run_type, pool, C_WINDOW), cold[pool]) for pool in Pool
    }


def decision(
    store: Store, run_type: RunType, latest: TimedReading | None, now: datetime
) -> GateDecision:
    """The Quota reserve gate for ``run_type`` against ``latest``."""
    if run_type.reserve_ratio is None:
        return gate(run_type, {}, now, {})
    reading = latest.reading if latest is not None else None
    return gate(run_type, pools(reading), now, consumption(store, run_type))


class QuotaGuard:
    """Quota readings, the queue pause and the gate for queued jobs.

    Without a reader (no ``[quota]`` configured) nothing is read: not-gated jobs run, gated
    ones are held, and the queue is never paused for quota or login.
    """

    def __init__(
        self,
        store: Store,
        reader: QuotaReader | None,
        alerter: Alerter,
        clock: Callable[[], datetime],
        *,
        interval: timedelta = READ_INTERVAL,
    ) -> None:
        self._store = store
        self._reader = reader
        self._alerter = alerter
        self._clock = clock
        self._interval = interval
        self._lock = threading.Lock()

    def latest(self) -> TimedReading | None:
        return self._store.latest_quota_reading() if self._reader is not None else None

    def refresh(self, *, force: bool = False) -> TimedReading | None:
        """The latest reading, read anew when ``force``d, when the latest is older than the
        read interval, or when a quota pause's wait has ended since the latest."""
        reader = self._reader
        if reader is None:
            return None
        with self._lock:
            now = self._clock()
            latest = self._store.latest_quota_reading()
            pause = self._store.pause()
            due = force or latest is None or now - latest.at >= self._interval
            if pause is not None and pause.until is not None and latest is not None:
                due = due or latest.at < pause.until <= now
            return self._read(reader, now) if due else latest

    def allows(self, job: Job, latest: TimedReading | None) -> bool:
        """Whether the Quota reserve gate lets ``job`` start on ``latest``."""
        return decision(self._store, job.run_type, latest, self._clock()).allowed

    def after_run(self, job: Job, before: TimedReading | None, *, finished: bool) -> None:
        """Read the quota after a run that ran phases; a finished run adds a ``c`` sample per
        pool whose window did not change during the run."""
        reader = self._reader
        if reader is None:
            return
        with self._lock:
            after = self._read(reader, self._clock())
        if not finished or before is None:
            return
        old, new = pools(before.reading), pools(after.reading)
        for pool in Pool:
            if pool in old and pool in new:
                delta = consumption_sample(old[pool], new[pool], after.at)
                if delta is not None:
                    self._store.add_quota_sample(job.run_type, pool, delta, job.id, after.at)

    def phase_failed(self, error_kind: ErrorKind, where: str) -> QuotaReading | None:
        """A phase of ``where`` failed with ``error_kind``: pause the queue when that is the
        account's doing, and return the quota reading taken right after the failure
        (``None`` for ``auth_failed``). Without a reader nothing could end a pause, so the
        queue is not paused and the job simply goes back to it."""
        reader = self._reader
        if reader is None:
            return None
        with self._lock:
            now = self._clock()
            if error_kind is ErrorKind.AUTH_FAILED:
                until = now + self._interval
                self._pause(PauseReason.LOGIN, f"{where} returned auth_failed", now, until)
                return None
            timed = self._read(reader, now)
            if error_kind is ErrorKind.QUOTA_EXHAUSTED and self._store.pause() is None:
                resets = [b.reset_time for b in pools(timed.reading).values()]
                until = max(min(resets, default=now), now + self._interval)
                self._pause(PauseReason.QUOTA, f"{where} returned quota_exhausted", now, until)
            return timed.reading

    def _read(self, reader: QuotaReader, now: datetime) -> TimedReading:
        timed = TimedReading(now, reader.read_quota())
        self._store.record_quota_reading(timed.at, timed.reading)
        self._apply(timed)
        return timed

    def _apply(self, timed: TimedReading) -> None:
        reading, now = timed.reading, timed.at
        if reading.error_kind is ErrorKind.AUTH_FAILED:
            until = now + self._interval
            self._pause(PauseReason.LOGIN, "agy usage asks to sign in", now, until)
            return
        if reading.error_kind is not None:
            log.warning("quota reading failed: %s", reading.error_kind.value)
            return
        empty = exhausted(reading)
        if empty:
            until = max(b.reset_time for b in empty.values())
            self._pause(PauseReason.QUOTA, describe_exhausted(empty), now, until)
            return
        current = self._store.pause()
        if current is None:
            return
        if current.until is not None and now < current.until:
            return
        self._store.clear_pause()
        log.warning("queue resumed: %s cleared", _LABEL[current.reason])

    def _pause(
        self, reason: PauseReason, detail: str, now: datetime, until: datetime | None
    ) -> None:
        current = self._store.pause()
        same = current is not None and current.reason is reason
        since = current.since if current is not None and same else now
        self._store.set_pause(Pause(reason, detail, since, until))
        if not same:
            log.warning("queue paused: %s: %s", _LABEL[reason], detail)
            self._alerter.alert(
                Alert(_ALERT_KIND[reason], f"queue paused: {_LABEL[reason]}: {detail}")
            )
