"""``kibitz`` command-line entry point.

Subcommands register on the subparsers created in ``build_parser`` and set a ``handler``
default: a callable taking the parsed arguments and returning the exit status.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import signal
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import NoReturn

from kibitzbot.config import Config, ConfigError, load_config
from kibitzbot.profile import ProjectProfile, WriteStage, effective_stage
from kibitzbot.profiles import load_profiles
from kibitzbot.store import JobStatus, Store


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kibitz", description="Self-hosted issue triage bot.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('kibitzbot')}")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("KIBITZ_CONFIG", "kibitz.toml")),
        help="service config file (default: $KIBITZ_CONFIG or ./kibitz.toml)",
    )
    commands = parser.add_subparsers(dest="command", metavar="<command>")

    serve = commands.add_parser("serve", help="run the webhook server and the run queue")
    serve.set_defaults(handler=_serve)

    status = commands.add_parser("status", help="show issue states, the queue and profiles")
    status.set_defaults(handler=_status)

    drafts = commands.add_parser("drafts", help="list Drafts and their review results")
    drafts.set_defaults(handler=_drafts)

    retry = commands.add_parser("retry", help="queue a triage run for an issue")
    retry.add_argument("issue", metavar="<owner/name>#<number>")
    retry.set_defaults(handler=_retry)

    project = commands.add_parser("project", help="per-project runtime settings")
    project_commands = project.add_subparsers(dest="project_command", metavar="<command>")
    stage = project_commands.add_parser(
        "stage",
        help="set the runtime write-stage override (emergency stop); "
        "the effective stage never exceeds the profile's",
    )
    stage.add_argument("repo", metavar="<owner/name>")
    stage.add_argument("stage", choices=[s.value for s in WriteStage])
    stage.set_defaults(handler=_project_stage)

    index = commands.add_parser("index", help="the local issue index")
    index_commands = index.add_subparsers(dest="index_command", metavar="<command>")
    sync = index_commands.add_parser(
        "sync", help="reconcile a repository's index now (the first run backfills its history)"
    )
    sync.add_argument("repo", metavar="<owner/name>")
    sync.add_argument("--full", action="store_true", help="walk the whole history again")
    sync.set_defaults(handler=_index_sync)
    search = index_commands.add_parser(
        "search", help="search the index as the search_issues tool does"
    )
    search.add_argument("repo", metavar="<owner/name>")
    search.add_argument("query")
    search.add_argument("--state", choices=["open", "closed", "all"], default="all")
    search.add_argument("--limit", type=int, default=10)
    show = index_commands.add_parser(
        "show", help="one thread as the fetch_issue_thread tool returns it"
    )
    show.add_argument("issue", metavar="<owner/name>#<number>")
    show.add_argument("--page", type=int, default=1)
    for query in (search, show):
        cutoff = query.add_mutually_exclusive_group()
        cutoff.add_argument("--as-of", help="cutoff time (ISO 8601 with time zone)")
        cutoff.add_argument(
            "--before",
            type=int,
            metavar="<number>",
            help="cutoff at the creation time of this issue, as in its Replay",
        )
    search.set_defaults(handler=_index_search)
    show.set_defaults(handler=_index_show)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    try:
        return handler(args)
    except ConfigError as exc:
        print(f"kibitz: {exc}", file=sys.stderr)
        return 2


def _config(args: argparse.Namespace) -> Config:
    return load_config(args.config)


def _serve(args: argparse.Namespace) -> int:
    from kibitzbot.service import RunLockBusy, serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = _config(args)
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        serve(config)
    except RunLockBusy:
        print("kibitz: another process is already running the queue", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


def _interrupt(signum: int, frame: object) -> NoReturn:
    raise KeyboardInterrupt


def _retry(args: argparse.Namespace) -> int:
    from kibitzbot.github import GitHubError
    from kibitzbot.service import RunLockBusy, build_orchestrator, run_lock

    match = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", args.issue)
    if match is None:
        print("kibitz: expected <owner/name>#<number>", file=sys.stderr)
        return 2
    repo, number = match.group(1), int(match.group(2))
    config = _config(args)
    try:
        orchestrator = build_orchestrator(config)
        job_id = orchestrator.retry(repo, number)
    except (ValueError, OSError, GitHubError) as exc:
        print(f"kibitz: {exc}", file=sys.stderr)
        return 1
    try:
        with run_lock(config.lock_file, wait=False):
            orchestrator.recover()
            orchestrator.step()
    except RunLockBusy:
        print(f"queued as job {job_id}; the running serve will execute it")
        return 0
    record = orchestrator.store.get_issue(repo, number)
    state = record.state.value if record else "unknown"
    detail = f" ({record.last_error})" if record and record.last_error else ""
    print(f"{repo}#{number}: {state}{detail}")
    draft = orchestrator.store.draft_for(repo, number)
    if draft:
        print(f"Draft: {draft[0]}#{draft[1]}")
    return 0


def _status(args: argparse.Namespace) -> int:
    config = _config(args)
    store = Store(config.database)
    loaded = load_profiles(config.profiles_dir)
    print(f"profiles: {', '.join(sorted(p.repo for p in loaded.profiles.values())) or 'none'}")
    for profile in sorted(loaded.profiles.values(), key=lambda p: p.repo.casefold()):
        print(f"  {_stage_line(profile, store.stage_override(profile.repo))}")
    for error in loaded.errors:
        print(f"  rejected: {error}")
    for status in (JobStatus.RUNNING, JobStatus.QUEUED):
        jobs = store.jobs(status)
        print(f"{status.value}: {len(jobs)}")
        for job in jobs:
            note = f" - {job.result}" if job.result else ""
            print(f"  job {job.id} {job.lane.value} {job.kind.value} {job.repo}#{job.number}{note}")
    issues = store.issues()
    print(f"issues: {len(issues)}")
    for issue in issues:
        note = f" - {issue.last_error}" if issue.last_error else ""
        print(f"  {issue.repo}#{issue.number} {issue.state.value}{note}")
    _print_quota(config, store)
    return 0


def _print_quota(config: Config, store: Store) -> None:
    """Both quota pools (read now), the queue pause, the Quota reserve gate of every run type
    and the heartbeat status."""
    from kibitzbot.heartbeat import queue_health
    from kibitzbot.quota import RunType, pools
    from kibitzbot.quota_guard import decision, pause_text, when
    from kibitzbot.service import quota_reader
    from kibitzbot.store import TimedReading

    now = datetime.now(UTC)
    latest = None
    try:
        reader = quota_reader(config)
    except FileNotFoundError as exc:
        print(f"quota: {exc}")
        reader = None
    if config.quota is None:
        print("quota: not configured; runs under the Quota reserve never start")
    elif reader is not None:
        latest = TimedReading(now, reader.read_quota())
        if latest.reading.error_kind is None:
            print(f"quota: read {when(now)}")
        else:
            print(f"quota: reading failed ({latest.reading.error_kind.value})")
            latest = store.latest_quota_reading()
            if latest is not None:
                print(f"quota: last reading by the service {when(latest.at)}")
    if latest is not None:
        for pool, bucket in pools(latest.reading).items():
            print(
                f"  {pool.value}: {bucket.remaining_fraction:.1%} left,"
                f" resets {when(bucket.reset_time)}"
            )
    pause = store.pause()
    print(f"queue: paused - {pause_text(pause)}" if pause else "queue: not paused")
    print("Quota reserve:")
    for run_type in RunType:
        gate = decision(store, run_type, latest, now)
        verdict = "can start" if gate.allowed else "held by the Quota reserve"
        if pause is not None:
            verdict = "waits (queue paused)"
        if not gate.gated:
            print(f"  {run_type.value}: not gated, {verdict}")
            continue
        print(f"  {run_type.value} (R {run_type.reserve_ratio:.2f}): {verdict}")
        for line in gate.lines:
            left = "unknown" if line.remaining is None else f"{line.remaining:.1%}"
            print(
                f"    {line.pool.value}: {left} left, needs {line.required:.1%}"
                f" (reserve {line.reserve:.1%} + c {line.c * 100:.2f}pp)"
            )
    health = queue_health(
        store, now, lambda job: decision(store, job.run_type, latest, now).allowed
    )
    print(f"heartbeat: {'up' if health.up else 'down'} - {health.message}")


def _project_stage(args: argparse.Namespace) -> int:
    config = _config(args)
    profile = load_profiles(config.profiles_dir).profiles.get(args.repo.casefold())
    if profile is None:
        print(f"kibitz: {args.repo}: no usable profile", file=sys.stderr)
        return 1
    stage = WriteStage(args.stage)
    Store(config.database).set_stage_override(profile.repo, stage, datetime.now(UTC))
    print(_stage_line(profile, stage))
    return 0


def _stage_line(profile: ProjectProfile, override: WriteStage | None) -> str:
    effective = effective_stage(profile.write_stage, override)
    return (
        f"{profile.repo}: write stage {effective.value}"
        f" (profile {profile.write_stage.value}, override {override.value if override else 'none'})"
    )


def _drafts(args: argparse.Namespace) -> int:
    store = Store(_config(args).database)
    drafts = store.drafts()
    if not drafts:
        print("no Drafts")
    for draft in drafts:
        review = draft.review.value if draft.review else "unreviewed"
        print(
            f"{draft.repo}#{draft.number} -> {draft.shadow_repo}#{draft.shadow_number}"
            f"  posts: {draft.posts}  latest review: {review}"
        )
    return 0


def _index_sync(args: argparse.Namespace) -> int:
    from kibitzbot.github import GitHubError, NotInstalled
    from kibitzbot.index.store import IndexStore
    from kibitzbot.index.sync import IndexSync
    from kibitzbot.service import index_reader, utc_now

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = _config(args)
    reader = index_reader(config, Store(config.database))
    sync = IndexSync(IndexStore(config.database), reader, utc_now)
    started = time.monotonic()
    try:
        report = sync.reconcile(args.repo, full=args.full)
    except NotInstalled:
        print(
            f"kibitz: {args.repo} is not covered by an App installation; list it in "
            "[index] public_read_repos with public_read_installation, or install the App",
            file=sys.stderr,
        )
        return 1
    except GitHubError as exc:
        print(f"kibitz: {exc}", file=sys.stderr)
        return 1
    finally:
        reader.revoke_tokens()
    kind = "complete" if report.complete else "incremental"
    requests = ", ".join(f"{k} {v}" for k, v in sorted(reader.requests.items()))
    print(
        f"{report.repo}: {kind} sync, {report.fetched} fetched, {report.removed} removed; "
        f"{time.monotonic() - started:.0f}s, requests: {requests}"
    )
    return 0


def _index_tool(args: argparse.Namespace, repo: str, name: str, arguments: dict) -> int:
    from kibitzbot.index.query import IssueIndex, index_tools
    from kibitzbot.index.store import IndexStore

    store = IndexStore(_config(args).database)
    as_of = None
    if args.as_of:
        as_of = datetime.fromisoformat(args.as_of.replace("Z", "+00:00"))
        if as_of.tzinfo is None:
            print("kibitz: --as-of needs a time zone", file=sys.stderr)
            return 2
    elif args.before is not None:
        anchor = store.get(repo, args.before)
        if anchor is None:
            print(f"kibitz: {repo}#{args.before} is not in the index", file=sys.stderr)
            return 1
        as_of = anchor.created_at
    tool = {t.name: t for t in index_tools(IssueIndex(store).cut(repo, as_of))}[name]
    result = tool.call(arguments)
    print(f"as of: {as_of.isoformat() if as_of else 'latest sync'}")
    print(result.text)
    return 1 if result.is_error else 0


def _index_search(args: argparse.Namespace) -> int:
    return _index_tool(
        args,
        args.repo,
        "search_issues",
        {"query": args.query, "state": args.state, "limit": args.limit},
    )


def _index_show(args: argparse.Namespace) -> int:
    match = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", args.issue)
    if match is None:
        print("kibitz: expected <owner/name>#<number>", file=sys.stderr)
        return 2
    return _index_tool(
        args,
        match.group(1),
        "fetch_issue_thread",
        {"number": int(match.group(2)), "page": args.page},
    )
