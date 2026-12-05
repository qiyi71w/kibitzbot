"""Quota reserve: pure rules over ``agy usage --json`` readings.

The Harness account has two Gemini quota pools, ``gemini-weekly`` and ``gemini-5h``. Part
of each pool is the Quota reserve: kept for the account owner, shrinking in proportion to
the time left until the pool resets. A gated run may start only when, for both pools,

    f - R * (t_reset / T) >= c

with ``f`` the pool's ``remaining_fraction``, ``t_reset`` the time left until its
``reset_time`` (clamped to ``[0, T]``), ``T`` the pool's window (7 days, 5 hours), ``R``
the run type's reserve ratio and ``c`` the run type's expected consumption of that pool:
the rolling mean of its last ``C_WINDOW`` measured samples, or a cold-start value before
there are any. All fractions are in ``[0, 1]``; 1 pp is 0.01.

Run types without a reserve ratio (new-issue triage, Reporter and Maintainer Follow-ups)
are not gated: they run whatever the reserve, and wait in the queue only while a pool is
exhausted or the login has expired.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from kibitzbot.harness.agy import QuotaBucket, QuotaReading

C_WINDOW = 10
"""Samples in the rolling mean of ``c``."""

_TOLERANCE = 1e-9
"""Float slack at the gate boundary: a pool exactly on its line may start."""


class Pool(StrEnum):
    WEEKLY = "gemini-weekly"
    FIVE_HOUR = "gemini-5h"

    @property
    def window(self) -> timedelta:
        """``T``: the length of the pool's quota window."""
        return timedelta(days=7) if self is Pool.WEEKLY else timedelta(hours=5)


class RunType(StrEnum):
    """What a run is, for the Quota reserve gate and for measuring ``c``."""

    TRIAGE = "triage"
    """New issue, reopen or operator ``retry``: not gated. Also the run type of the job that
    reopens an issue for its Reporter, which runs no phase."""
    FOLLOW_UP = "follow_up"
    """Follow-up triggered by the Reporter or a Maintainer: not gated."""
    THIRD_PARTY_FOLLOW_UP = "third_party_follow_up"
    """Follow-up triggered by someone who is neither the Reporter nor a Maintainer."""
    REPLAY_PRE_FIX = "replay_pre_fix"
    """Replay at the commit before the fix: Classification and Reproduction."""
    REPLAY_POST_FIX = "replay_post_fix"
    """Replay at the fix: Classification only."""

    @property
    def reserve_ratio(self) -> float | None:
        """``R``; ``None`` for run types the gate does not hold."""
        return RESERVE_RATIO.get(self)


RESERVE_RATIO: Mapping[RunType, float] = {
    RunType.REPLAY_PRE_FIX: 0.60,
    RunType.REPLAY_POST_FIX: 0.60,
    RunType.THIRD_PARTY_FOLLOW_UP: 0.20,
}

_FULL_RUN_C: Mapping[Pool, float] = {Pool.WEEKLY: 0.0062, Pool.FIVE_HOUR: 0.0249}

COLD_START_C: Mapping[RunType, Mapping[Pool, float]] = {
    RunType.REPLAY_PRE_FIX: _FULL_RUN_C,
    RunType.REPLAY_POST_FIX: {Pool.WEEKLY: 0.0007, Pool.FIVE_HOUR: 0.0029},
    RunType.THIRD_PARTY_FOLLOW_UP: _FULL_RUN_C,
}
"""``c`` of each gated run type before it has measured samples (one spike run each)."""


class QuotaReader(Protocol):
    """Reads the account's quota; ``AgyHarness`` is the production reader."""

    def read_quota(self) -> QuotaReading: ...


def pools(reading: QuotaReading | None) -> dict[Pool, QuotaBucket]:
    """The Gemini pools in ``reading``; empty when the reading failed."""
    if reading is None or reading.error_kind is not None:
        return {}
    by_id = {bucket.id: bucket for bucket in reading.buckets}
    return {pool: by_id[pool.value] for pool in Pool if pool.value in by_id}


def exhausted(reading: QuotaReading | None) -> dict[Pool, QuotaBucket]:
    """Pools of ``reading`` with nothing left."""
    return {pool: b for pool, b in pools(reading).items() if b.remaining_fraction <= 0}


def reserve(ratio: float, pool: Pool, reset_time: datetime, now: datetime) -> float:
    """``R * (t_reset / T)``: the share of ``pool`` kept for the account owner at ``now``."""
    left = min(max(reset_time - now, timedelta(0)), pool.window)
    return ratio * (left / pool.window)


def rolling_c(samples: Sequence[float], cold_start: float) -> float:
    """Mean of the newest ``C_WINDOW`` samples (oldest first); ``cold_start`` without any."""
    recent = samples[-C_WINDOW:]
    return sum(recent) / len(recent) if recent else cold_start


@dataclass(frozen=True, slots=True)
class PoolLine:
    """One pool against the gate: what is left, what must be left."""

    pool: Pool
    remaining: float | None
    """``f``; ``None`` when the reading has no such pool (or failed)."""
    reserve: float
    """``R * (t_reset / T)``; the full ``R`` when the reset time is unknown."""
    c: float

    @property
    def required(self) -> float:
        """The line ``f`` has to reach: reserve plus ``c``."""
        return self.reserve + self.c

    @property
    def ok(self) -> bool:
        return self.remaining is not None and self.remaining - self.required >= -_TOLERANCE


@dataclass(frozen=True, slots=True)
class GateDecision:
    run_type: RunType
    allowed: bool
    lines: tuple[PoolLine, ...]
    """One line per pool for a gated run type; empty for one the gate does not hold."""

    @property
    def gated(self) -> bool:
        return self.run_type.reserve_ratio is not None


def gate(
    run_type: RunType,
    buckets: Mapping[Pool, QuotaBucket],
    now: datetime,
    c: Mapping[Pool, float],
) -> GateDecision:
    """Whether a run of ``run_type`` may start now, given both pools and ``c`` per pool.

    Not-gated run types always may. A gated one may only when every pool clears its line;
    a missing pool (failed reading) holds it.
    """
    ratio = run_type.reserve_ratio
    if ratio is None:
        return GateDecision(run_type, True, ())
    lines = []
    for pool in Pool:
        bucket = buckets.get(pool)
        if bucket is None:
            lines.append(PoolLine(pool, None, ratio, c[pool]))
        else:
            lines.append(
                PoolLine(
                    pool,
                    bucket.remaining_fraction,
                    reserve(ratio, pool, bucket.reset_time, now),
                    c[pool],
                )
            )
    return GateDecision(run_type, all(line.ok for line in lines), tuple(lines))


def consumption_sample(before: QuotaBucket, after: QuotaBucket, after_at: datetime) -> float | None:
    """What a run used of one pool, ``f_before - f_after``; ``None`` when unusable.

    Unusable when the pool may have reset during the run, because the remaining fractions
    then belong to different windows: the pre-run ``reset_time`` was reached by the time
    of the post-run reading, or the ``reset_time`` changed while the pool was in use. (A
    full pool reports a ``reset_time`` that moves with the reading time until it is first
    used, so a change from a full pool alone is not a reset.) A negative difference is
    unusable too.
    """
    if before.reset_time <= after_at:
        return None
    if after.reset_time != before.reset_time and before.remaining_fraction < 1:
        return None
    delta = before.remaining_fraction - after.remaining_fraction
    return delta if delta >= 0 else None
