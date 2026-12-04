"""Quota reserve gate in the queue, pause and resume, ``c`` samples, heartbeat and Kuma.

Driven from signed webhooks, ``Env.step``, the workflow fake runner, a fake quota reader
and a local Kuma push receiver; assertions are on issue and queue state, the heartbeats
the receiver got, alerts and logs.
"""

from __future__ import annotations

import logging
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import TARGET, Env, write_config
from kibitzbot.alerts import Alert, AlertKind
from kibitzbot.cli import main
from kibitzbot.config import ConfigError
from kibitzbot.harness.agy import QuotaReading
from kibitzbot.heartbeat import KumaAlerter, KumaPush, load_push_url
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.quota import Pool, RunType
from kibitzbot.quota_guard import consumption
from kibitzbot.store import JobKind, JobStatus, Lane
from kibitzbot.testing.fake_github import serve_http
from kibitzbot.testing.fake_quota import FakeQuotaReader, login_required, quota_reading
from kibitzbot.testing.fake_runner import (
    FAKE_CONVERSATION_ID,
    classification_verdict,
    failed,
    follow_up_verdict,
    reproduction_verdict,
    succeeded,
)
from kibitzbot.testing.kuma import PUSH_ID, KumaReceiver, serve_kuma
from kibitzbot.testing.webhooks import issue_comment
from kibitzbot.trigger import MERGE_WINDOW

NEEDS_REPRO = classification_verdict()
NO_REPRO = classification_verdict(needs_reproduction=False)
FIVE_MINUTES = timedelta(minutes=5)
FIXTURES = Path(__file__).parent / "fixtures" / "agy"


def reading(
    env: Env,
    weekly: float = 0.9,
    five_hour: float = 0.9,
    *,
    weekly_left: timedelta = timedelta(days=3.5),
    five_hour_left: timedelta = timedelta(hours=2.5),
) -> QuotaReading:
    """Both pools, their resets ``*_left`` from now."""
    return quota_reading(
        weekly,
        five_hour,
        weekly_reset=env.clock.now + weekly_left,
        five_hour_reset=env.clock.now + five_hour_left,
    )


@pytest.fixture
def quota(env: Env) -> FakeQuotaReader:
    env.quota = FakeQuotaReader(reading(env))
    return env.quota


@pytest.fixture
def kuma() -> KumaReceiver:
    with serve_kuma() as receiver:
        yield receiver


def kuma_env(env: Env, kuma: KumaReceiver, script: list) -> KumaPush:
    push = KumaPush(kuma.url)
    env.start(script, alerter=KumaAlerter(push))
    return push


def last_push(kuma: KumaReceiver) -> tuple[str, str]:
    return kuma.pushes[-1]["status"], kuma.pushes[-1]["msg"]


def queue_replay(env: Env, number: int, run_type: RunType = RunType.REPLAY_PRE_FIX) -> int:
    env.github.add_issue(TARGET, number, title="t", body="b", author="reporter")
    return env.store.enqueue(
        Lane.REPLAY, JobKind.TRIAGE, TARGET, number, "replay", env.clock.now, run_type=run_type
    )


# Quota reserve gate --------------------------------------------------------------------


def test_gate_holds_a_replay_job_while_one_pool_is_below_its_line(
    env: Env, quota: FakeQuotaReader
) -> None:
    # 5h pool: 2.5 h of 5 left -> needs 0.30 + 2.49 pp; it has 0.30.
    quota.reading = reading(env, weekly=0.9, five_hour=0.30)
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    replay = queue_replay(env, 2)
    env.open_issue(1)
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert [c.issue.number for c in env.runner.calls] == [1]
    assert [j.id for j in env.store.jobs(JobStatus.QUEUED)] == [replay]

    quota.reading = reading(env, weekly=0.9, five_hour=0.9)
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.clock.advance(FIVE_MINUTES)
    env.step()

    assert [c.issue.number for c in env.runner.calls] == [2]
    assert env.store.jobs(JobStatus.QUEUED) == []


def test_gated_jobs_never_start_without_quota_readings(env: Env) -> None:
    env.start([])
    queue_replay(env, 2)
    env.step()

    assert env.runner.calls == []
    assert len(env.store.jobs(JobStatus.QUEUED)) == 1


# c: cold start, rolling samples, resets ------------------------------------------------


def test_runs_measure_c_per_run_type_and_drop_samples_across_a_reset(
    env: Env, quota: FakeQuotaReader
) -> None:
    assert consumption(env.store, RunType.REPLAY_PRE_FIX) == {
        Pool.WEEKLY: 0.0062,
        Pool.FIVE_HOUR: 0.0249,
    }
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))] * 2)
    quota.then(reading(env, 0.90, 0.90), reading(env, 0.88, 0.85))
    queue_replay(env, 1)
    env.step()

    c = consumption(env.store, RunType.REPLAY_PRE_FIX)
    assert c[Pool.WEEKLY] == pytest.approx(0.02)
    assert c[Pool.FIVE_HOUR] == pytest.approx(0.05)

    # Second run: the 5h pool reset while it ran, so only the weekly sample counts.
    env.clock.advance(FIVE_MINUTES)
    quota.then(
        reading(env, 0.88, 0.80),
        reading(env, 0.84, 0.99, five_hour_left=timedelta(hours=5)),
    )
    queue_replay(env, 2)
    env.step()

    c = consumption(env.store, RunType.REPLAY_PRE_FIX)
    assert c[Pool.WEEKLY] == pytest.approx((0.02 + 0.04) / 2)
    assert c[Pool.FIVE_HOUR] == pytest.approx(0.05)
    # Other run types keep their own c.
    assert consumption(env.store, RunType.REPLAY_POST_FIX)[Pool.WEEKLY] == 0.0007


# Quota exhaustion ----------------------------------------------------------------------


def test_exhausted_pool_queues_new_issues_until_the_reset(
    env: Env, quota: FakeQuotaReader, kuma: KumaReceiver
) -> None:
    quota.reading = reading(env, weekly=0.5, five_hour=0.0, five_hour_left=timedelta(hours=1))
    kuma_env(env, kuma, [])
    env.open_issue(1)
    env.step()

    assert env.state(TARGET, 1) == "queued"
    assert env.runner.calls == []
    status, msg = last_push(kuma)
    assert status == "down"
    assert "quota exhausted" in msg
    assert "gemini-5h at 0%" in msg

    # Before the reset nothing starts, even when a reading shows quota again.
    quota.reading = reading(env)
    env.clock.advance(timedelta(minutes=30))
    env.step()
    assert env.state(TARGET, 1) == "queued"

    push = kuma_env(env, kuma, [(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.clock.advance(timedelta(minutes=31))
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert env.orchestrator is not None
    env.orchestrator.beat(push)
    assert last_push(kuma) == ("up", "OK")


def test_phase_quota_exhausted_waits_for_the_reset(env: Env, quota: FakeQuotaReader) -> None:
    env.start(
        [
            (Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)),
            (Phase.REPRODUCTION, failed(ErrorKind.QUOTA_EXHAUSTED)),
        ]
    )
    env.open_issue(1)
    env.step()

    assert env.state(TARGET, 1) == "queued"
    [alert] = env.alerter.alerts
    assert alert.kind is AlertKind.QUOTA_EXHAUSTED

    env.clock.advance(timedelta(hours=2))
    env.step()
    assert env.state(TARGET, 1) == "queued"

    env.start([(Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED))])
    env.clock.advance(timedelta(minutes=31))
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert env.runner.calls[0].session_ref.conversation_id == FAKE_CONVERSATION_ID


def test_unknown_harness_error_with_a_pool_at_0_goes_back_to_the_queue(
    env: Env, quota: FakeQuotaReader
) -> None:
    env.start([(Phase.CLASSIFICATION, failed(ErrorKind.HARNESS_ERROR))])
    quota.then(reading(env), reading(env, five_hour=0.0, five_hour_left=timedelta(hours=1)))
    env.open_issue(1)
    env.step()

    record = env.store.get_issue(TARGET, 1)
    assert record is not None
    assert record.state.value == "queued"
    assert record.last_error == "classification: harness_error (quota exhausted: gemini-5h at 0%)"
    [run] = env.store.runs_for(TARGET, 1)
    assert run.note == "treated as quota exhausted: gemini-5h at 0%"
    assert env.store.pause() is not None

    quota.reading = reading(env)
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.clock.advance(timedelta(hours=1, minutes=1))
    env.step()
    assert env.state(TARGET, 1) == "reported"


def test_unknown_harness_error_with_quota_left_still_fails(
    env: Env, quota: FakeQuotaReader
) -> None:
    env.start([(Phase.CLASSIFICATION, failed(ErrorKind.HARNESS_ERROR))])
    env.open_issue(1)
    env.step()

    assert env.state(TARGET, 1) == "failed"
    assert env.store.pause() is None


def test_pause_written_after_the_queue_check_holds_every_new_job(
    env: Env, quota: FakeQuotaReader
) -> None:
    # Every refresh reads the quota, so releasing the merge window reads it once more
    # between the queue's pause check and the claim, as a heartbeat can.
    no_wait = timedelta(0)
    env.start([(Phase.CLASSIFICATION, succeeded(NO_REPRO))], quota_interval=no_wait)
    env.open_issue(1)
    env.step()
    env.deliver("issue_comment", issue_comment(TARGET, 1, "reporter", "Still failing."))
    env.step()
    orchestrator = env.start(
        [
            (Phase.CLASSIFICATION, succeeded(NO_REPRO)),
            (Phase.FOLLOW_UP, succeeded(follow_up_verdict())),
        ],
        quota_interval=no_wait,
    )
    env.open_issue(2, author="reporter2")
    orchestrator.process_events()
    env.clock.advance(MERGE_WINDOW)
    quota.then(reading(env), reading(env, five_hour=0.0, five_hour_left=timedelta(hours=1)))
    orchestrator.run_queue()

    assert env.runner.calls == []
    assert env.store.pause() is not None
    queued = env.store.jobs(JobStatus.QUEUED)
    assert [(j.kind, j.number) for j in queued] == [(JobKind.TRIAGE, 2), (JobKind.FOLLOW_UP, 1)]

    quota.reading = reading(env)
    env.clock.advance(timedelta(hours=1, minutes=1))
    env.step()

    calls = [(c.phase, c.issue.number) for c in env.runner.calls]
    assert calls == [(Phase.CLASSIFICATION, 2), (Phase.FOLLOW_UP, 1)]


# Login failure -------------------------------------------------------------------------


def test_login_failure_at_a_quota_read_pauses_until_a_read_succeeds(
    env: Env, quota: FakeQuotaReader, kuma: KumaReceiver
) -> None:
    quota.reading = login_required()
    push = kuma_env(env, kuma, [])
    env.open_issue(1)
    env.step()

    assert env.state(TARGET, 1) == "queued"
    assert len(env.store.jobs(JobStatus.QUEUED)) == 1
    status, msg = last_push(kuma)
    assert status == "down"
    assert "login expired" in msg

    # Signed in again: within one read interval the queue resumes on its own.
    quota.reading = reading(env)
    push = kuma_env(env, kuma, [(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.step()
    assert env.state(TARGET, 1) == "queued"
    env.clock.advance(FIVE_MINUTES)
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert env.orchestrator is not None
    env.orchestrator.beat(push)
    assert last_push(kuma) == ("up", "OK")


@pytest.mark.parametrize("discovered_by", ["runner", "recheck"])
def test_login_failure_during_a_run_keeps_the_event_and_resumes_its_session(
    env: Env, quota: FakeQuotaReader, kuma: KumaReceiver, discovered_by: str
) -> None:
    error = ErrorKind.AUTH_FAILED if discovered_by == "runner" else ErrorKind.HARNESS_ERROR
    script = [(Phase.CLASSIFICATION, succeeded(NEEDS_REPRO)), (Phase.REPRODUCTION, failed(error))]
    push = kuma_env(env, kuma, script)
    if discovered_by == "recheck":
        quota.then(reading(env), login_required())
    env.open_issue(1)
    env.step()

    assert env.state(TARGET, 1) == "queued"
    assert env.store.writes_for(TARGET, 1) == []
    status, msg = last_push(kuma)
    assert status == "down"
    assert "login expired" in msg
    assert env.orchestrator is not None
    beat = env.orchestrator.beat(push)
    assert not beat.up

    quota.reading = reading(env)
    push = kuma_env(
        env,
        kuma,
        [(Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED))],
    )
    env.clock.advance(FIVE_MINUTES)
    env.step()

    assert env.state(TARGET, 1) == "reported"
    assert [c.phase for c in env.runner.calls] == [Phase.REPRODUCTION]
    assert env.runner.calls[0].session_ref.conversation_id == FAKE_CONVERSATION_ID
    env.orchestrator.beat(push)
    assert last_push(kuma) == ("up", "OK")


# Heartbeat -----------------------------------------------------------------------------


def test_heartbeat_is_up_with_queued_work_and_down_for_a_two_hour_backlog(
    env: Env, quota: FakeQuotaReader, kuma: KumaReceiver
) -> None:
    push = kuma_env(env, kuma, [(Phase.CLASSIFICATION, succeeded(NO_REPRO))])
    env.open_issue(1)
    assert env.orchestrator is not None
    assert env.orchestrator.beat(push).up
    assert last_push(kuma) == ("up", "OK")

    env.clock.advance(timedelta(hours=2, minutes=1))
    env.orchestrator.beat(push)
    status, msg = last_push(kuma)
    assert status == "down"
    assert msg == "queue backlog: the oldest unprocessed live event has waited 2h01m"

    env.step()
    env.orchestrator.beat(push)
    assert last_push(kuma) == ("up", "OK")


def test_jobs_held_by_the_quota_reserve_are_not_a_backlog(
    env: Env, quota: FakeQuotaReader, kuma: KumaReceiver
) -> None:
    quota.reading = reading(env, weekly=0.1)
    push = kuma_env(env, kuma, [])
    env.github.add_issue(TARGET, 3, title="t", body="b", author="reporter")
    env.store.enqueue(
        Lane.LIVE,
        JobKind.TRIAGE,
        TARGET,
        3,
        "comment",
        env.clock.now,
        run_type=RunType.THIRD_PARTY_FOLLOW_UP,
    )
    env.clock.advance(timedelta(hours=3))
    env.step()

    assert env.runner.calls == []
    assert env.orchestrator is not None
    assert env.orchestrator.beat(push).up


def test_alerts_and_heartbeats_carry_no_secret(
    env: Env, kuma: KumaReceiver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    push = KumaPush(kuma.url)
    KumaAlerter(push).alert(Alert(AlertKind.LOGIN_EXPIRED, f"cannot reach {kuma.url}"))
    assert push.push(False, "token ghp_" + "a" * 36 + " leaked")
    kuma.status_code = 500
    assert not push.push(True, "OK")

    assert [p["status"] for p in kuma.pushes] == ["down", "down", "up"]
    for sent in kuma.pushes:
        assert PUSH_ID not in sent["msg"]
        assert "ghp_" not in sent["msg"]
    assert PUSH_ID not in caplog.text
    assert "heartbeat push failed: HTTP 500" in caplog.text


def test_blocked_writes_alert_is_logged_but_not_a_down(kuma: KumaReceiver) -> None:
    KumaAlerter(KumaPush(kuma.url)).alert(
        Alert(AlertKind.WRITES_BLOCKED, "github-token in comment")
    )
    assert kuma.pushes == []


def test_push_url_file_must_be_private(tmp_path: Path, kuma: KumaReceiver) -> None:
    path = tmp_path / "kuma-push-url"
    path.write_text(kuma.url + "\n")
    path.chmod(0o644)
    with pytest.raises(ConfigError, match="owner only") as raised:
        load_push_url(path)
    assert PUSH_ID not in str(raised.value)
    path.chmod(0o600)
    assert load_push_url(path) == kuma.url


# CLI -----------------------------------------------------------------------------------


def status_with_recording(env: Env, recording: str) -> None:
    """``kibitz status`` whose ``agy usage --json`` replays a recorded agy run."""
    command = [sys.executable, "-m", "kibitzbot.testing.fake_agy", "--recording"]
    command.append(str(FIXTURES / recording))
    extra = f"[quota]\nagy_home = 'quota-home'\nagy_command = {command!r}\n".replace("'", '"')
    (env.tmp / "quota-home").mkdir()
    with serve_http(env.github) as url:
        config = write_config(env, url, extra=extra)
        assert main(["--config", str(config), "status"]) == 0


def test_status_shows_pools_reserve_lines_and_what_may_start(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    status_with_recording(env, "usage-json")
    out = capsys.readouterr().out

    assert "  gemini-weekly: 100.0% left, resets " in out
    assert "  gemini-5h: 100.0% left, resets " in out
    assert "queue: not paused" in out
    assert "  triage: not gated, can start" in out
    assert "  replay_pre_fix (R 0.60): " in out
    assert "  third_party_follow_up (R 0.20): " in out
    assert "(reserve " in out
    assert "+ c 0.62pp)" in out
    assert "heartbeat: up - OK" in out


def test_status_reports_an_expired_login(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    status_with_recording(env, "auth-sign-in-usage")
    out = capsys.readouterr().out

    assert "quota: reading failed (auth_failed)" in out
    assert "  replay_pre_fix (R 0.60): held by the Quota reserve" in out
    assert "    gemini-weekly: unknown left" in out
