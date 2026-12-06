"""The Orchestrator service: webhook intake, event routing, the run queue and ``serve``.

Flow: ``WebhookReceiver`` verifies and stores each delivery, then acknowledges it.
``Orchestrator.step`` routes stored events (installations, Draft reviews, trigger policy),
refreshes the issue-index items the events touched, releases the Follow-up merge windows
that have ended, runs queued jobs one at a time and applies the retention periods. Only
the process holding the run lock executes jobs, so runs stay globally serial even when
``retry`` and ``serve`` run side by side. ``serve`` also reconciles the issue index
periodically in a thread of its own.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import logging
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from kibitzbot.alerts import Alerter, RecordingAlerter
from kibitzbot.clone_pool import ClonePool
from kibitzbot.config import Config, ConfigError
from kibitzbot.drafts import DraftPublisher, parse_review
from kibitzbot.github import GitHubApp, GitHubError, NotInstalled, RateLimited
from kibitzbot.harness.agy import DEFAULT_PRINT_TIMEOUTS, AgyHarness
from kibitzbot.heartbeat import Health, KumaAlerter, KumaPush, load_push_url, queue_health
from kibitzbot.index.query import IssueIndex
from kibitzbot.index.store import IndexStore
from kibitzbot.index.sync import IndexSync
from kibitzbot.phases import Phase
from kibitzbot.profile import ProjectProfile
from kibitzbot.profiles import ProfileError, load_profiles, missing_labels
from kibitzbot.quota import QuotaReader, RunType
from kibitzbot.quota_guard import READ_INTERVAL, QuotaGuard
from kibitzbot.quota_guard import decision as quota_decision
from kibitzbot.render import DEFAULT_EXPLANATION_LIMIT
from kibitzbot.replay import ReplaySetup
from kibitzbot.replay import candidate as candidates
from kibitzbot.replay.clone import clone_pool_sources
from kibitzbot.replay.report import is_failure, latest_result
from kibitzbot.replay.samples import select_sample
from kibitzbot.replay.workflow import ReplayWorkflow
from kibitzbot.retention import RetentionPolicy, RetentionSweeper
from kibitzbot.runner import PhaseRunner
from kibitzbot.runtime.environment import DockerBackend, RuntimeConfig
from kibitzbot.runtime.phase_runner import ContainerPhaseRunner
from kibitzbot.store import (
    FollowUpStatus,
    Job,
    JobKind,
    JobStatus,
    Lane,
    ReplaySample,
    ReviewDecision,
    Store,
    TimedReading,
)
from kibitzbot.trigger import (
    AUTHOR_RATE_WINDOW,
    ISSUE_FOLLOW_UP_WINDOW,
    TRIAGED_STATES,
    Action,
    BatchAction,
    BatchEvent,
    BatchInput,
    EventKind,
    RateCounters,
    TriggerEvent,
    TriggerInput,
    decide,
    is_maintainer,
    plan_batch,
)
from kibitzbot.workflow import JobOutcome, TriageWorkflow
from kibitzbot.workflow_state import ACTIVE_STATES, IssueState
from kibitzbot.writes import WritePublisher

SWEEP_INTERVAL = timedelta(hours=1)
"""How often ``step`` applies the retention periods."""

_CHANGE_KINDS = {
    EventKind.COMMENT_CREATED: "comment",
    EventKind.COMMENT_EDITED: "comment_edited",
    EventKind.ISSUE_EDITED: "body_edited",
}
"""Follow-up event kinds (``kibitzbot.issue.ChangeKind`` values) by trigger event kind."""

log = logging.getLogger(__name__)

WEBHOOK_PATH = "/webhook/github"
MAX_PAYLOAD_BYTES = 25 * 1024 * 1024
"""GitHub caps webhook payloads at 25 MB."""

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


# Webhook intake -----------------------------------------------------------------------


def signature(secret: bytes, body: bytes) -> str:
    """The ``X-Hub-Signature-256`` value GitHub sends for ``body``."""
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


class WebhookReceiver:
    """Verifies a delivery and stores it before it is acknowledged."""

    def __init__(
        self, store: Store, secret: bytes, clock: Clock, on_event: Callable[[], None]
    ) -> None:
        self._store = store
        self._secret = secret
        self._clock = clock
        self._on_event = on_event

    def receive(self, headers: Mapping[str, str], body: bytes) -> tuple[int, str]:
        lower = {k.lower(): v for k, v in headers.items()}
        given = lower.get("x-hub-signature-256", "")
        if not hmac.compare_digest(given.encode(), signature(self._secret, body).encode()):
            return 401, "bad signature"
        event = lower.get("x-github-event")
        delivery = lower.get("x-github-delivery")
        if not event or not delivery:
            return 400, "missing event or delivery header"
        try:
            text = body.decode("utf-8")
            json.loads(text)
        except ValueError:
            return 400, "body is not UTF-8 JSON"
        if not self._store.insert_event(delivery, event, text, self._clock()):
            return 200, "duplicate delivery"
        self._on_event()
        return 202, "accepted"


def make_server(receiver: WebhookReceiver, port: int) -> ThreadingHTTPServer:
    """HTTP server on 127.0.0.1 that only answers ``POST /webhook/github``."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.path != WEBHOOK_PATH:
                self._reply(404, "not found")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_PAYLOAD_BYTES:
                self._reply(413, "payload too large")
                return
            body = self.rfile.read(length)
            status, message = receiver.receive(dict(self.headers.items()), body)
            self._reply(status, message)

        def do_GET(self) -> None:
            self._reply(404 if self.path != WEBHOOK_PATH else 405, "not found")

        def _reply(self, status: int, message: str) -> None:
            data = message.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            log.info("webhook %s", format % args)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


# Project profiles ---------------------------------------------------------------------


class ProjectRegistry:
    """Profiles by repository, each checked against the repository's labels before use.

    A profile whose mapped labels are missing pauses its project (fail closed) and the check
    is repeated on the next use until it passes. So does a repository the App cannot read at
    all (not installed, no ``[github] public_read_installation``). Failing to read the labels
    otherwise raises, so the caller keeps the event or job for later instead of dropping it.
    """

    def __init__(self, profiles_dir: Path, github: GitHubApp) -> None:
        loaded = load_profiles(profiles_dir)
        self._profiles = dict(loaded.profiles)
        self.load_errors = loaded.errors
        for error in loaded.errors:
            log.error("profile rejected: %s", error)
        self._github = github
        self._checked: set[str] = set()

    def has_profile(self, repo: str) -> bool:
        return repo.casefold() in self._profiles

    def active(self, repo: str) -> tuple[ProjectProfile | None, str | None]:
        """The repository's profile when usable, else ``None`` and why the project is paused."""
        key = repo.casefold()
        profile = self._profiles.get(key)
        if profile is None:
            return None, "no profile"
        if key in self._checked:
            return profile, None
        problem = label_problem(self._github, profile)
        if problem is not None:
            return None, f"project paused: {problem}"
        self._checked.add(key)
        return profile, None

    def repos(self) -> list[str]:
        """Repositories with a profile, paused or not."""
        return [profile.repo for profile in self._profiles.values()]


def label_problem(github: GitHubApp, profile: ProjectProfile) -> str | None:
    """Why ``profile`` cannot be used with its repository's labels (mapped labels missing,
    or the App cannot read the repository at all); ``None`` when it can. Other failures to
    read the labels raise."""
    try:
        labels = github.labels(profile.repo)
    except NotInstalled as exc:
        return str(exc)
    missing = missing_labels(profile, labels)
    if missing:
        return "labels missing from repository: " + ", ".join(missing)
    return None


# Orchestrator -------------------------------------------------------------------------


class Orchestrator:
    def __init__(
        self,
        store: Store,
        github: GitHubApp,
        registry: ProjectRegistry,
        runner: PhaseRunner,
        *,
        shadow_repo: str,
        operator: str,
        app_slug: str,
        clones: ClonePool,
        clock: Clock = utc_now,
        alerter: Alerter | None = None,
        explanation_limit: int = DEFAULT_EXPLANATION_LIMIT,
        quota: QuotaReader | None = None,
        quota_interval: timedelta = READ_INTERVAL,
        retention: RetentionSweeper | None = None,
        index: IndexSync | None = None,
        replay: ReplaySetup | None = None,
    ) -> None:
        self.store = store
        self._github = github
        self._registry = registry
        self._shadow_repo = shadow_repo
        self._operator = operator
        self._bot_login = f"{app_slug}[bot]"
        self._mention = f"@{app_slug}"
        self._clock = clock
        self.alerter = alerter or RecordingAlerter()
        self.quota = QuotaGuard(store, quota, self.alerter, clock, interval=quota_interval)
        self._writes = WritePublisher(
            store, github, DraftPublisher(github, shadow_repo), self.alerter, clock
        )
        self._workflow = TriageWorkflow(
            store,
            github,
            runner,
            self._writes,
            clones,
            clock,
            explanation_limit,
            self.quota,
            self._bot_login,
        )
        self._retention = retention
        self._swept_at: datetime | None = None
        self.index = index
        self._replay_setup = replay
        self._replay = (
            ReplayWorkflow(store, runner, replay.sources, replay.work_dir, clock, self.quota)
            if replay is not None
            else None
        )

    @property
    def registry(self) -> ProjectRegistry:
        return self._registry

    # Entry points ---------------------------------------------------------------------

    def step(self) -> None:
        """Route every stored event, refresh the index items they touched, release ended
        merge windows, then run queued jobs until the queue is idle; at most once per
        ``SWEEP_INTERVAL``, apply the retention periods."""
        self.process_events()
        self.refresh_index()
        self.release_windows()
        self.run_queue()
        self.sweep()

    def sweep(self) -> None:
        if self._retention is None:
            return
        now = self._clock()
        if self._swept_at is not None and now - self._swept_at < SWEEP_INTERVAL:
            return
        self._swept_at = now
        self._retention.sweep(self.store, now)

    def refresh_index(self) -> None:
        """Fetch the items webhooks marked; on failure they stay marked for the next step.
        While the index's GitHub budget is below ``[index] rate_floor`` the refresh is
        postponed rather than waited for, so queued runs are not held up."""
        if self.index is None:
            return
        try:
            self.index.refresh_marked()
        except RateLimited as exc:
            log.info("issue index refresh postponed: %s", exc)
        except (GitHubError, httpx.HTTPError) as exc:
            log.warning("issue index refresh postponed: %s", exc)

    def recover(self) -> int:
        """Call once when taking the run lock: runs cut off by a crash go back to the queue."""
        return self.store.recover()

    def retry(self, repo: str, number: int) -> int:
        """Operator trigger: queue a triage run for the issue, bypassing the trigger policy."""
        profile, problem = self._registry.active(repo)
        if profile is None:
            raise ValueError(f"{repo}: {problem}")
        now = self._clock()
        with self.store.transaction():
            record = self.store.get_issue(profile.repo, number)
            if record is None or record.state not in ACTIVE_STATES:
                self.store.set_state(profile.repo, number, IssueState.QUEUED, now)
            return self.store.enqueue(Lane.LIVE, JobKind.TRIAGE, profile.repo, number, "retry", now)

    def load_candidate(self, directory: Path, repo: str) -> candidates.Candidate:
        """``repo``'s candidate profile in ``directory`` (``kibitzbot.replay.candidate``),
        checked as the service checks the profiles it loads, the repository's labels
        included; ``CandidateError`` says why it cannot be queued."""
        candidate = candidates.load_candidate(directory, repo)
        problem = label_problem(self._github, candidate.profile)
        if problem is not None:
            raise candidates.CandidateError(f"{candidate.path}: {problem}")
        return candidate

    def queue_replay(
        self,
        repo: str,
        number: int,
        *,
        again: bool = False,
        candidate: candidates.Candidate | None = None,
    ) -> tuple[ReplaySample, list[int]]:
        """Select the issue as a Replay sample and queue its pre-fix and post-fix jobs in
        the Replay lane. A version whose result on its commit (the latest job that ran
        there, as the report scores it) did not fail is skipped unless ``again``; one whose
        latest result failed is queued again. Results and queued jobs of an earlier
        selection on other commits (another fix) are not reused, nor are jobs superseded
        before they ran. An excluded sample is stored, so the report lists it, but not
        queued.

        With ``candidate`` the jobs run with its snapshot instead of the service's profile
        (which the repository need not have). Its sample, jobs and results are its own
        (``CandidateSnapshot.key``): neither the deployed profile's nor another candidate's
        are reused or replaced, and the rules above apply within each."""
        setup = self._replay_setup
        if setup is None:
            raise ValueError("Replay is not configured")
        if candidate is None:
            profile, problem = self._registry.active(repo)
            if profile is None:
                raise ValueError(f"{repo}: {problem}")
        else:
            profile = candidate.profile
        snapshot = candidate.snapshot if candidate is not None else None
        now = self._clock()
        sample = replace(
            select_sample(setup.index, setup.sources, profile.repo, number, now),
            candidate=snapshot.key if snapshot is not None else "",
        )
        queued = []
        with self.store.transaction():
            self.store.save_replay_sample(sample)
            if sample.excluded is not None:
                return sample, queued
            for kind in (JobKind.REPLAY_PRE_FIX, JobKind.REPLAY_POST_FIX):
                commit = sample.commit_for(kind)
                result = latest_result(self.store, sample, kind)
                replayed = result is not None and not is_failure(result)
                if commit is not None and (again or not replayed):
                    queued.append(
                        self.store.enqueue_replay(kind, profile.repo, number, commit, now, snapshot)
                    )
        return sample, queued

    # Events ---------------------------------------------------------------------------

    def process_events(self) -> None:
        for event in self.store.pending_events():
            try:
                outcome = self._route(event.delivery_id, event.event, event.payload)
            except (GitHubError, httpx.HTTPError) as exc:
                log.warning("event %s left pending: %s", event.delivery_id, exc)
                return
            log.info("event %s (%s): %s", event.delivery_id, event.event, outcome)

    def _route(self, delivery: str, name: str, payload: dict[str, Any]) -> str:
        if name in ("installation", "installation_repositories"):
            outcome = self._installation(name, payload)
            listed = [
                repo["full_name"]
                for key in ("repositories", "repositories_added", "repositories_removed")
                for repo in payload.get(key) or []
            ]
            return self._finish(delivery, outcome, keep_payload=any(map(self._ours, listed)))
        repo = (payload.get("repository") or {}).get("full_name")
        if not repo:
            return self._finish(
                delivery, f"ignored: {name} event without a repository", keep_payload=False
            )
        if not self._ours(repo):
            # Any account can install the App: deliveries for its repositories pass the
            # signature check but are none of kibitzbot's business, so their content goes.
            return self._finish(delivery, "ignored: no profile", keep_payload=False)
        if repo.casefold() == self._shadow_repo.casefold():
            return self._finish(delivery, self._review(name, payload))
        if name not in ("issues", "issue_comment"):
            return self._finish(delivery, f"ignored: {name} event")
        if self.index is not None:
            # Every change to an issue or its comments, triaged or not, reaches the index.
            self.index.mark(repo, payload["issue"]["number"])
        profile, problem = self._registry.active(repo)
        if profile is None:
            return self._finish(delivery, f"ignored: {problem}")
        event = self._trigger_event(name, payload)
        if event is None:
            return self._finish(delivery, f"ignored: {name}.{payload.get('action')}")
        comment_id = int((payload.get("comment") or {}).get("id") or 0)
        return self._apply_trigger(delivery, profile, payload["issue"]["number"], event, comment_id)

    def _ours(self, repo: str) -> bool:
        """Whether ``repo`` is the shadow repository or has a profile."""
        return repo.casefold() == self._shadow_repo.casefold() or self._registry.has_profile(repo)

    def _finish(self, delivery: str, outcome: str, *, keep_payload: bool = True) -> str:
        self.store.finish_event(delivery, outcome, self._clock(), keep_payload=keep_payload)
        return outcome

    def _installation(self, name: str, payload: dict[str, Any]) -> str:
        outcome = self._record_installation(name, payload)
        # Both GitHub clients choose each repository's identity again from the new records.
        self._github.forget_installations()
        if self.index is not None:
            self.index.reader.forget_installations()
        return outcome

    def _record_installation(self, name: str, payload: dict[str, Any]) -> str:
        installation = payload["installation"]
        installation_id = int(installation["id"])
        account = (installation.get("account") or {}).get("login", "")
        action = payload.get("action")
        with self.store.transaction():
            if name == "installation" and action in ("deleted", "suspend"):
                self.store.remove_installation(installation_id)
                return f"installation {installation_id} removed"
            if name == "installation":
                repos = payload.get("repositories") or []
                removed = []
            else:
                repos = payload.get("repositories_added") or []
                removed = payload.get("repositories_removed") or []
            for repo in repos:
                self.store.set_installation(repo["full_name"], installation_id, account)
            for repo in removed:
                self.store.remove_installation_repo(repo["full_name"])
        return f"installation {installation_id}: +{len(repos)} -{len(removed)} repositories"

    def _review(self, name: str, payload: dict[str, Any]) -> str:
        if name != "issue_comment" or payload.get("action") != "created":
            return "ignored: shadow repository only takes Draft reviews"
        comment = payload["comment"]
        login = comment["user"]["login"]
        if login.casefold() != self._operator.casefold() or comment["user"].get("type") != "User":
            return "ignored: comment not by the operator"
        approve = parse_review(comment.get("body") or "")
        if approve is None:
            return "ignored: not a review command"
        target = self.store.draft_by_shadow(self._shadow_repo, payload["issue"]["number"])
        if target is None:
            return "ignored: not a Draft"
        decision = ReviewDecision.APPROVE if approve else ReviewDecision.WITHDRAW
        # The review answers the post the operator saw when making it, however late its
        # webhook is routed.
        made = datetime.fromisoformat(comment["created_at"]).astimezone(UTC)
        self.store.record_review(comment["id"], *target, login, decision, made)
        return f"review: {decision.value} for {target[0]} issue {target[1]}"

    def _trigger_event(self, name: str, payload: dict[str, Any]) -> TriggerEvent | None:
        action = payload.get("action")
        issue = payload["issue"]
        if name == "issues":
            if action == "edited" and "body" not in (payload.get("changes") or {}):
                return None  # the title, not the body: no Follow-up
            kind = {
                "opened": EventKind.ISSUE_OPENED,
                "reopened": EventKind.ISSUE_REOPENED,
                "closed": EventKind.ISSUE_CLOSED,
                "edited": EventKind.ISSUE_EDITED,
            }.get(action or "")
            user = payload.get("sender") or issue["user"]
            association = issue.get("author_association", "NONE")
            if kind is EventKind.ISSUE_EDITED:
                association = _association_of(user["login"], issue)
            body = issue.get("body") or ""
        else:
            kind = {
                "created": EventKind.COMMENT_CREATED,
                "edited": EventKind.COMMENT_EDITED,
            }.get(action or "")
            comment = payload["comment"]
            user = comment["user"]
            association = comment.get("author_association", "NONE")
            body = comment.get("body") or ""
        if kind is None:
            return None
        return TriggerEvent(
            kind=kind,
            actor=user["login"],
            actor_association=association,
            actor_is_bot=user.get("type") == "Bot" or user["login"] == self._bot_login,
            issue_author=issue["user"]["login"],
            issue_author_association=issue.get("author_association", "NONE"),
            issue_open=issue.get("state") == "open",
            is_pull_request="pull_request" in issue,
            body=body,
        )

    def _apply_trigger(
        self,
        delivery: str,
        profile: ProjectProfile,
        number: int,
        event: TriggerEvent,
        comment_id: int = 0,
    ) -> str:
        repo = profile.repo
        now = self._clock()
        job_id = None
        with self.store.transaction():
            record = self.store.get_issue(repo, number)
            if record is not None and event.kind is EventKind.ISSUE_CLOSED:
                self.store.set_closed(repo, number, now)
            elif record is not None and event.kind is EventKind.ISSUE_REOPENED:
                self.store.set_closed(repo, number, None)
            counters = RateCounters(
                self.store.count_triggers(event.actor, now - AUTHOR_RATE_WINDOW),
                self.store.count_started_jobs(
                    JobKind.FOLLOW_UP, repo, number, now - ISSUE_FOLLOW_UP_WINDOW
                ),
            )
            decision = decide(
                TriggerInput(
                    event=event,
                    issue_state=record.state if record else None,
                    counters=counters,
                    profile=profile,
                    mention=self._mention,
                    closed_by_bot=record is not None and self.store.bot_closed(repo, number),
                    no_close=record is not None and record.no_close,
                    now=now,
                )
            )
            if decision.marks_no_close:
                self.store.mark_reopened(repo, number, now)
            if decision.action is Action.SKIP:
                self.store.set_state(repo, number, IssueState.SKIPPED, now)
            elif decision.action is Action.TRIAGE:
                self.store.set_state(repo, number, IssueState.QUEUED, now)
                job_id = self.store.enqueue(Lane.LIVE, JobKind.TRIAGE, repo, number, delivery, now)
                if decision.counts_toward_limit:
                    self.store.log_trigger(repo, event.actor, now, accepted=True)
            elif decision.action is Action.REOPEN:
                # Not gated by the Quota reserve: the reopen runs no phase and spends no quota.
                self.store.enqueue(
                    Lane.LIVE, JobKind.REOPEN, repo, number, delivery, now, run_type=RunType.TRIAGE
                )
            elif decision.action is Action.FOLLOW_UP and decision.run_at is not None:
                self._add_follow_up_event(
                    delivery, repo, number, event, comment_id, now, FollowUpStatus.PENDING
                )
                self.store.set_window(repo, number, decision.run_at)
            elif decision.action is Action.THROTTLED:
                self.store.log_trigger(repo, event.actor, now, accepted=False)
                if event.kind in _CHANGE_KINDS:
                    self._add_follow_up_event(
                        delivery,
                        repo,
                        number,
                        event,
                        comment_id,
                        now,
                        FollowUpStatus.THROTTLED,
                        decision.reason,
                    )
            outcome = self._finish(delivery, f"{decision.action.value}: {decision.reason}")
        if job_id is not None:
            self._writes.acknowledge(job_id, profile, number)
        return outcome

    def _add_follow_up_event(
        self,
        delivery: str,
        repo: str,
        number: int,
        event: TriggerEvent,
        comment_id: int,
        now: datetime,
        status: FollowUpStatus,
        note: str | None = None,
    ) -> None:
        self.store.add_follow_up_event(
            repo,
            number,
            delivery,
            _CHANGE_KINDS[event.kind],
            event.actor,
            event.actor_association,
            event.issue_author,
            comment_id,
            event.body,
            now,
            status,
            note,
        )

    # Merge windows --------------------------------------------------------------------

    def release_windows(self) -> None:
        """Turn every ended merge window into at most one queued Follow-up job."""
        now = self._clock()
        for repo, number in self.store.due_windows(now):
            outcome = self._release(repo, number, now)
            log.info("merge window %s#%s: %s", repo, number, outcome)

    def _release(self, repo: str, number: int, now: datetime) -> str:
        latest = self.quota.refresh()
        third_party = quota_decision(self.store, RunType.THIRD_PARTY_FOLLOW_UP, latest, now)
        with self.store.transaction():
            record = self.store.get_issue(repo, number)
            pending = self.store.follow_up_events(repo, number, FollowUpStatus.PENDING)
            # A Follow-up running, or back in the queue with its Follow-up Verdict already
            # taken, has read its batch: the window waits for it and becomes a new job.
            under_way = any(
                job.kind is JobKind.FOLLOW_UP
                and job.repo.casefold() == repo.casefold()
                and job.number == number
                and (
                    job.status is JobStatus.RUNNING
                    or Phase.FOLLOW_UP in self.store.completed_runs(job.id)
                )
                for job in self.store.unfinished_jobs(Lane.LIVE)
            )
            if record is not None and record.closed_at is None:
                if record.state in ACTIVE_STATES:
                    return "waiting for the triage under way"
                if under_way:
                    return "waiting for the Follow-up under way"
            self.store.close_window(repo, number)
            ids = [event.id for event in pending]
            if record is None or record.closed_at is not None or record.state not in TRIAGED_STATES:
                self.store.mark_follow_up_events(
                    ids, FollowUpStatus.DROPPED, note="issue left the Follow-up states"
                )
                return "dropped: issue closed or no longer triaged"
            authors = {e.actor.casefold() for e in pending if not is_maintainer(e.association)}
            plan = plan_batch(
                BatchInput(
                    events=tuple(BatchEvent(e.id, e.actor, e.association) for e in pending),
                    reporter=pending[0].reporter if pending else "",
                    author_triggers_last_hour={
                        author: self.store.count_triggers(author, now - AUTHOR_RATE_WINDOW)
                        for author in authors
                    },
                    issue_follow_ups_last_day=self.store.count_started_jobs(
                        JobKind.FOLLOW_UP, repo, number, now - ISSUE_FOLLOW_UP_WINDOW
                    ),
                    third_party_allowed=third_party.allowed,
                )
            )
            actors = {event.id: event.actor for event in pending}
            for event_id, reason in plan.throttled.items():
                self.store.mark_follow_up_events([event_id], FollowUpStatus.THROTTLED, note=reason)
                self.store.log_trigger(repo, actors[event_id], now, accepted=False)
            if plan.action is BatchAction.DEGRADED:
                self.store.mark_follow_up_events(
                    list(plan.kept), FollowUpStatus.DEGRADED, note=plan.reason
                )
            elif plan.action is BatchAction.RUN and plan.run_type is not None:
                for author in plan.charged:
                    self.store.log_trigger(repo, author, now, accepted=True)
                job_id = self.store.enqueue(
                    Lane.LIVE,
                    JobKind.FOLLOW_UP,
                    repo,
                    number,
                    f"merge window ({plan.reason})",
                    now,
                    priority=plan.priority,
                    run_type=plan.run_type,
                )
                job = self.store.job(job_id)
                # A batch joining a Follow-up still queued for the issue: the job takes the
                # higher category of the two.
                run_type = plan.run_type
                if RunType.FOLLOW_UP in (job.run_type, plan.run_type):
                    run_type = RunType.FOLLOW_UP
                self.store.set_job_class(job_id, run_type, min(job.priority, plan.priority))
                self.store.mark_follow_up_events(
                    list(plan.kept), FollowUpStatus.BATCHED, job_id=job_id
                )
            return f"{plan.action.value}: {plan.reason}"

    # Queue ----------------------------------------------------------------------------

    def run_queue(self) -> None:
        """Run jobs one at a time; stop early when a job had to go back to the queue.

        Nothing starts while the queue is paused (login expired, quota exhausted). Each run
        is preceded by a quota reading, which is also the input of the Quota reserve gate:
        a job the gate holds stays queued and the jobs behind it may run. Before any job is
        taken, webhooks stored since the last routing are routed and ended merge windows
        released: live work that arrived meanwhile goes before a Replay job, and a job sees
        what those events changed (a reopen's never-close mark keeps a queued rerun from
        closing the issue again, and the queued triage it supersedes is replaced by one that
        starts from scratch in a new session). A run already going is never interrupted.
        """
        while True:
            started = self._clock()
            latest = self.quota.refresh()
            if self.store.pause() is not None:
                return
            if self.store.next_job(lambda job, seen=latest: self.quota.allows(job, seen)) is None:
                return
            self.process_events()
            self.release_windows()
            before = latest
            if latest is None or latest.at < started:
                before = self.quota.refresh(force=True)
                if self.store.pause() is not None:
                    return
            job = self.store.claim(lambda job, seen=before: self.quota.allows(job, seen))
            if job is None:
                return
            runs = self.store.run_count(job.id)
            try:
                profile, problem = self._job_profile(job)
                if profile is None:
                    now = self._clock()
                    with self.store.transaction():
                        if not job.kind.is_replay:
                            self.store.set_state(
                                job.repo, job.number, IssueState.FAILED, now, last_error=problem
                            )
                        self.store.finish_job(job.id, f"failed: {problem}", now)
                    log.warning("job %s failed: %s", job.id, problem)
                    continue
                outcome = self._run_job(job, profile)
            except (GitHubError, httpx.HTTPError) as exc:
                self.store.requeue_job(job.id, f"GitHub unavailable: {exc}")
                log.warning("job %s back in queue: %s", job.id, exc)
                self._after_run(job, before, runs, finished=False)
                return
            self._after_run(job, before, runs, finished=not outcome.requeued)
            log.info("job %s %s#%s: %s", job.id, job.repo, job.number, outcome.result)
            if outcome.requeued:
                return

    def _after_run(
        self, job: Job, before: TimedReading | None, runs: int, *, finished: bool
    ) -> None:
        if self.store.run_count(job.id) > runs:
            self.quota.after_run(job, before, finished=finished)

    def _job_profile(self, job: Job) -> tuple[ProjectProfile | None, str | None]:
        """The profile the job runs with: a candidate Replay job's snapshot, else the
        service's own profile when usable (else ``None`` and why not)."""
        snapshot = self.store.replay_job(job.id).candidate if job.kind.is_replay else None
        if snapshot is None:
            return self._registry.active(job.repo)
        try:
            return candidates.snapshot_profile(snapshot), None
        except ProfileError as exc:
            return None, str(exc)

    def _run_job(self, job: Job, profile: ProjectProfile) -> JobOutcome:
        if not job.kind.is_replay:
            return self._workflow.run(job, profile)
        if self._replay is None:
            self.store.finish_job(job.id, "failed: Replay is not configured", self._clock())
            return JobOutcome(False, "failed: Replay is not configured")
        return self._replay.run(job, profile)

    # Health ---------------------------------------------------------------------------

    def health(self) -> Health:
        """Down while the queue is paused or live events wait too long; up otherwise."""
        latest = self.quota.latest()
        return queue_health(self.store, self._clock(), lambda job: self.quota.allows(job, latest))

    def beat(self, push: KumaPush | None) -> Health:
        """One heartbeat: the periodic quota reading, then the health, pushed to Kuma."""
        self.quota.refresh()
        health = self.health()
        if push is not None:
            push.push(health.up, health.message)
        return health


def _association_of(login: str, issue: dict[str, Any]) -> str:
    """Association of an issue editor: known only when the editor is the Reporter."""
    return issue.get("author_association", "NONE") if login == issue["user"]["login"] else "NONE"


# Wiring -------------------------------------------------------------------------------


def _fake_runner(config: Config) -> PhaseRunner:
    from kibitzbot.testing.fake_runner import FakePhaseRunner
    from kibitzbot.testing.runner_script import load_runner_script

    return FakePhaseRunner(load_runner_script(Path(config.runner.options["script"])))


CONTAINER_OPTIONS = frozenset(
    {"state_dir", "container_runtime", "prefix", "print_timeouts", "shared_group", "upstream_proxy"}
)
"""``[runner]`` settings of ``kind = "container"``, each a ``RuntimeConfig`` field."""


def runtime_config(config: Config) -> RuntimeConfig:
    """The run environment's settings from ``[runner]`` (``kind = "container"``); Exec
    image definitions come from the config's ``profiles_dir``."""
    options = config.runner.options
    unknown = sorted(set(options) - CONTAINER_OPTIONS)
    if unknown:
        raise ConfigError(f"runner: unknown setting(s) for kind 'container': {', '.join(unknown)}")
    if "state_dir" not in options:
        raise ConfigError("runner: missing 'state_dir' for kind 'container'")
    timeouts = dict(DEFAULT_PRINT_TIMEOUTS)
    table = options.get("print_timeouts", {})
    if not isinstance(table, dict):
        raise ConfigError("runner: 'print_timeouts' must be a table of seconds per phase")
    for name, seconds in table.items():
        try:
            phase = Phase(name)
        except ValueError:
            raise ConfigError(f"runner: print_timeouts: unknown phase {name!r}") from None
        if isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds <= 0:
            raise ConfigError(f"runner: print_timeouts.{name} must be a positive number")
        timeouts[phase] = float(seconds)
    extra: dict[str, Any] = {}
    for key in ("container_runtime", "prefix", "upstream_proxy"):
        if key in options:
            if not isinstance(options[key], str) or not options[key]:
                raise ConfigError(f"runner: {key!r} must be a non-empty string")
            extra[key] = options[key]
    if "upstream_proxy" in extra and not extra["upstream_proxy"].startswith("http://"):
        raise ConfigError("runner: 'upstream_proxy' must be an http://host:port URL")
    if "shared_group" in options:
        if not isinstance(options["shared_group"], bool):
            raise ConfigError("runner: 'shared_group' must be true or false")
        extra["shared_group"] = options["shared_group"]
    return RuntimeConfig(
        state_dir=Path(options["state_dir"]),
        profiles_dir=config.profiles_dir,
        print_timeouts=timeouts,
        **extra,
    )


def container_runner(config: Config) -> ContainerPhaseRunner:
    """The real Phase runner: Harness and Exec containers on the local Docker daemon.

    The issue index in the config's database supplies each run's ``search_issues`` and
    ``fetch_issue_thread`` tools (cut off at the run's ``as_of``) and the duplicate
    candidates of the Classification prompt; an empty index gives no candidates. Image
    pruning keeps the candidate Exec images that unfinished Replay jobs in the database
    still need.
    """
    index = IssueIndex(IndexStore(config.database))
    store = Store(config.database)
    runtime = runtime_config(config)
    backend = DockerBackend(
        runtime,
        run_tools=index.tools_for,
        retained_images=lambda: candidates.retained_images(store, runtime.prefix),
    )
    return ContainerPhaseRunner(
        backend=backend,
        runs_dir=backend.layout.runs,
        records_dir=backend.layout.records,
        print_timeouts=backend.config.print_timeouts,
        duplicate_candidates=index.duplicate_candidates,
        run_dir_mode=0o2770 if backend.config.shared_group else 0o700,
    )


RUNNER_FACTORIES: dict[str, Callable[[Config], PhaseRunner]] = {
    "fake": _fake_runner,
    "container": container_runner,
}
"""Phase runner implementations selectable with ``[runner] kind`` in the config."""


def quota_reader(config: Config) -> QuotaReader | None:
    """``agy usage --json``: on the host in the configured quota HOME, or with ``[quota]
    reader = "container"`` in a Harness container on the run environment's credential
    store; ``None`` without ``[quota]``."""
    if config.quota is None:
        return None
    if config.quota.reader == "container":
        if config.runner.kind != "container":
            raise ConfigError('quota: reader "container" needs [runner] kind = "container"')
        return DockerBackend(runtime_config(config))
    home = config.quota.agy_home
    if home is None:
        raise ConfigError("quota: missing 'agy_home'")
    return AgyHarness(
        home=home,
        log_dir=home / "logs",
        agy_command=config.quota.agy_command,
    )


def kuma_push(config: Config) -> KumaPush | None:
    if config.alerts is None:
        return None
    return KumaPush(load_push_url(config.alerts.kuma_push_url_file))


def retention_sweeper(config: Config, runner: PhaseRunner) -> RetentionSweeper | None:
    """The sweeper over the container runner's state directory (its session store and run
    records); ``None`` for a runner that keeps no such state.

    Conversation files belong to the run containers' user, so they are deleted with the run
    environment's own remover (a helper container on the same state directory).
    """
    if not isinstance(runner, ContainerPhaseRunner) or not isinstance(
        runner.backend, DockerBackend
    ):
        return None
    backend = runner.backend
    return RetentionSweeper(
        backend.layout.sessions,
        backend.layout.records,
        RetentionPolicy(config.retention.session_after_close, config.retention.agy_logs),
        backend.remove,
    )


def build_orchestrator(
    config: Config,
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Clock = utc_now,
) -> Orchestrator:
    factory = RUNNER_FACTORIES.get(config.runner.kind)
    if factory is None:
        raise ValueError(f"unknown runner kind {config.runner.kind!r}")
    store = Store(config.database)
    github = github_app(
        config, transport=transport, clock=clock, installation_lookup=store.installation_for
    )
    runner = factory(config)
    push = kuma_push(config)
    registry = ProjectRegistry(config.profiles_dir, github)
    clones = ClonePool(config.clone_pool, config.clone_remote, github.installation_token)
    return Orchestrator(
        store,
        github,
        registry,
        runner,
        shadow_repo=config.shadow.repo,
        operator=config.shadow.operator,
        app_slug=config.github.app_slug,
        clones=clones,
        clock=clock,
        alerter=KumaAlerter(push) if push is not None else None,
        explanation_limit=config.explanation_limit,
        quota=quota_reader(config),
        quota_interval=config.quota.read_interval if config.quota else READ_INTERVAL,
        retention=retention_sweeper(config, runner),
        index=index_sync(config, store, transport=transport, clock=clock),
        replay=replay_setup(config, clones, github),
    )


def replay_setup(config: Config, clones: ClonePool, github: GitHubApp) -> ReplaySetup:
    """Replay over the issue index in the database; restricted clones are built from the
    clone pool's clone of each repository, synced with its default branch, and kept next to
    the database while their job runs."""
    return ReplaySetup(
        index=IssueIndex(IndexStore(config.database)),
        sources=clone_pool_sources(clones, github),
        work_dir=config.database.parent / "replay",
    )


def index_sync(
    config: Config,
    store: Store,
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Clock = utc_now,
) -> IndexSync:
    """The index's writer, reading through ``index_reader``."""
    reader = index_reader(config, store, transport=transport, clock=clock)
    return IndexSync(IndexStore(config.database), reader, clock)


def index_reader(
    config: Config,
    store: Store,
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Clock = utc_now,
) -> GitHubApp:
    """The index's GitHub reads: ``github_app`` with the ``[index] rate_floor`` pause."""
    return github_app(
        config,
        transport=transport,
        clock=clock,
        installation_lookup=store.installation_for,
        rate_floor=config.index.rate_floor,
    )


def github_app(
    config: Config,
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Clock = utc_now,
    installation_lookup: Callable[[str], int | None] = lambda repo: None,
    rate_floor: int | None = None,
) -> GitHubApp:
    """The one way kibitzbot reaches GitHub: the App, reading repositories without it
    through ``[github] public_read_installation`` (public data only) or failing closed."""
    return GitHubApp(
        config.github.app_id,
        config.github.private_key_file.read_text(encoding="utf-8"),
        api_url=config.github.api_url,
        transport=transport,
        clock=clock,
        installation_lookup=installation_lookup,
        public_read_installation=config.github.public_read_installation,
        rate_floor=rate_floor,
    )


def reconcile_index(sync: IndexSync, repos: list[str]) -> None:
    """One reconciliation of every repository; a failing repository does not stop the rest."""
    for repo in repos:
        try:
            report = sync.reconcile(repo)
        except NotInstalled as exc:
            log.error("issue index: %s", exc)
        except (GitHubError, httpx.HTTPError) as exc:
            log.warning("issue index: reconciling %s failed: %s", repo, exc)
        else:
            log.info(
                "issue index: %s %s, %d fetched, %d removed",
                repo,
                "backfilled" if report.complete else "reconciled",
                report.fetched,
                report.removed,
            )


class RunLockBusy(RuntimeError):
    pass


@contextmanager
def run_lock(path: Path, *, wait: bool) -> Iterator[None]:
    """Exclusive lock held by the one process allowed to execute runs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise RunLockBusy(str(path)) from exc
        yield
    finally:
        os.close(fd)


def serve(config: Config) -> None:
    """Run the webhook server, the worker and the heartbeat until the process is interrupted."""
    with run_lock(config.lock_file, wait=False):
        orchestrator = build_orchestrator(config)
        recovered = orchestrator.recover()
        if recovered:
            log.info("re-queued %d interrupted job(s)", recovered)
        wake = threading.Event()
        stop = threading.Event()
        secret = config.github.webhook_secret_file.read_bytes().strip()
        receiver = WebhookReceiver(orchestrator.store, secret, utc_now, wake.set)
        server = make_server(receiver, config.port)
        http_thread = threading.Thread(target=server.serve_forever, daemon=True)
        http_thread.start()
        beat_thread = threading.Thread(
            target=_heartbeats,
            args=(orchestrator, kuma_push(config), config.heartbeat_seconds, wake, stop),
            daemon=True,
        )
        beat_thread.start()
        if orchestrator.index is not None:
            threading.Thread(
                target=_index_reconciliation,
                args=(
                    orchestrator.index,
                    orchestrator.registry.repos(),
                    config.index.reconcile_interval.total_seconds(),
                    stop,
                ),
                daemon=True,
            ).start()
        log.info("listening on 127.0.0.1:%d%s", config.port, WEBHOOK_PATH)
        try:
            while True:
                orchestrator.step()
                wake.wait(config.poll_seconds)
                wake.clear()
        finally:
            stop.set()
            server.shutdown()
            server.server_close()


def _heartbeats(
    orchestrator: Orchestrator,
    push: KumaPush | None,
    interval: float,
    wake: threading.Event,
    stop: threading.Event,
) -> None:
    """Heartbeat thread: beats while runs go on in the worker; a resumed queue wakes it."""
    while not stop.is_set():
        paused = orchestrator.store.pause() is not None
        orchestrator.beat(push)
        if paused and orchestrator.store.pause() is None:
            wake.set()
        stop.wait(interval)


def _index_reconciliation(
    sync: IndexSync, repos: list[str], interval: float, stop: threading.Event
) -> None:
    """Index thread: reconcile at start (the first pass backfills), then every interval."""
    while not stop.is_set():
        reconcile_index(sync, repos)
        stop.wait(interval)
