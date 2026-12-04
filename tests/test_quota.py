"""Quota reserve formula, ``c`` and consumption samples (pure functions)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from kibitzbot.harness.agy import QuotaBucket
from kibitzbot.quota import (
    COLD_START_C,
    Pool,
    RunType,
    consumption_sample,
    gate,
    rolling_c,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
C = {Pool.WEEKLY: 0.0062, Pool.FIVE_HOUR: 0.0249}


def buckets(
    weekly: float,
    five_hour: float,
    *,
    weekly_left: timedelta = timedelta(days=7),
    five_hour_left: timedelta = timedelta(hours=1),
) -> dict[Pool, QuotaBucket]:
    return {
        Pool.WEEKLY: QuotaBucket(Pool.WEEKLY.value, weekly, NOW + weekly_left),
        Pool.FIVE_HOUR: QuotaBucket(Pool.FIVE_HOUR.value, five_hour, NOW + five_hour_left),
    }


def weekly_line(weekly: float, left: timedelta, run_type: RunType = RunType.REPLAY_PRE_FIX):
    decision = gate(run_type, buckets(weekly, 1.0, weekly_left=left), NOW, C)
    return decision, decision.lines[0]


@pytest.mark.parametrize(
    ("left", "required"),
    [(timedelta(days=7), 0.61), (timedelta(days=3.5), 0.31), (timedelta(days=1), 0.09)],
)
def test_weekly_examples_with_c_062pp(left: timedelta, required: float) -> None:
    _, line = weekly_line(0.95, left)
    assert line.pool is Pool.WEEKLY
    assert round(line.required, 2) == required
    assert line.required == pytest.approx(0.60 * (left / timedelta(days=7)) + 0.0062)


@pytest.mark.parametrize("left", [timedelta(days=7), timedelta(days=3.5), timedelta(days=1)])
def test_a_pool_exactly_on_its_line_may_start_and_just_below_may_not(left: timedelta) -> None:
    required = 0.60 * (left / timedelta(days=7)) + 0.0062
    assert weekly_line(required, left)[0].allowed
    assert not weekly_line(required - 0.0001, left)[0].allowed


def test_the_reserve_is_zero_once_the_reset_has_passed_and_capped_at_r() -> None:
    _, after_reset = weekly_line(0.0062, -timedelta(minutes=1))
    assert after_reset.reserve == 0
    assert after_reset.ok
    _, far = weekly_line(0.9, timedelta(days=30))
    assert far.reserve == pytest.approx(0.60)


def test_third_party_follow_up_keeps_a_smaller_reserve() -> None:
    decision, line = weekly_line(0.11, timedelta(days=3.5), RunType.THIRD_PARTY_FOLLOW_UP)
    assert line.required == pytest.approx(0.10 + 0.0062)
    assert decision.allowed


@pytest.mark.parametrize(
    ("weekly", "five_hour", "allowed"),
    [(0.9, 0.9, True), (0.9, 0.1, False), (0.1, 0.9, False)],
)
def test_both_pools_must_clear_their_line(weekly: float, five_hour: float, allowed: bool) -> None:
    # 5h pool: 2.5 h of 5 left -> 0.30 reserve + 2.49 pp; weekly: 3.5 days -> 0.30 + 0.62 pp.
    pools = buckets(
        weekly, five_hour, weekly_left=timedelta(days=3.5), five_hour_left=timedelta(hours=2.5)
    )
    assert gate(RunType.REPLAY_POST_FIX, pools, NOW, C).allowed is allowed


def test_a_missing_pool_holds_a_gated_run() -> None:
    only_weekly = {Pool.WEEKLY: buckets(1.0, 1.0)[Pool.WEEKLY]}
    decision = gate(RunType.REPLAY_PRE_FIX, only_weekly, NOW, C)
    assert not decision.allowed
    assert decision.lines[1].remaining is None


@pytest.mark.parametrize("run_type", [RunType.TRIAGE, RunType.FOLLOW_UP])
def test_new_issues_and_reporter_or_maintainer_follow_ups_are_not_gated(
    run_type: RunType,
) -> None:
    decision = gate(run_type, {}, NOW, {})
    assert decision.allowed
    assert not decision.gated
    assert decision.lines == ()


def test_cold_start_values() -> None:
    assert COLD_START_C[RunType.REPLAY_PRE_FIX] == C
    assert COLD_START_C[RunType.THIRD_PARTY_FOLLOW_UP] == C
    assert COLD_START_C[RunType.REPLAY_POST_FIX] == {Pool.WEEKLY: 0.0007, Pool.FIVE_HOUR: 0.0029}


def test_c_is_the_mean_of_the_newest_ten_samples() -> None:
    assert rolling_c([], 0.0062) == 0.0062
    assert rolling_c([0.01, 0.03], 0.0062) == pytest.approx(0.02)
    eleven = [1.0] + [0.01] * 10
    assert rolling_c(eleven, 0.0062) == pytest.approx(0.01)


def bucket(fraction: float, reset: datetime) -> QuotaBucket:
    return QuotaBucket(Pool.FIVE_HOUR.value, fraction, reset)


def test_sample_is_the_drop_within_one_window() -> None:
    reset = NOW + timedelta(hours=3)
    assert consumption_sample(bucket(0.9, reset), bucket(0.87, reset), NOW) == pytest.approx(0.03)


def test_sample_across_a_reset_is_dropped() -> None:
    old_reset = NOW + timedelta(minutes=10)
    new_reset = NOW + timedelta(hours=5)
    # The pre-run reset time has passed by the post-run reading.
    after_reset = NOW + timedelta(minutes=30)
    assert consumption_sample(bucket(0.2, old_reset), bucket(0.98, new_reset), after_reset) is None
    # The reset time changed while the pool was in use.
    assert consumption_sample(bucket(0.5, old_reset), bucket(0.4, new_reset), NOW) is None
    # Remaining went up without a visible reset.
    assert consumption_sample(bucket(0.5, old_reset), bucket(0.6, old_reset), NOW) is None


def test_a_full_pool_starting_its_window_is_not_a_reset() -> None:
    before = bucket(1.0, NOW + timedelta(hours=5))
    after = bucket(0.97, NOW + timedelta(hours=5, minutes=2))
    assert consumption_sample(before, after, NOW + timedelta(minutes=2)) == pytest.approx(0.03)
