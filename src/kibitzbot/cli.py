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
from typing import TYPE_CHECKING, NoReturn

from kibitzbot.config import Config, ConfigError, load_config
from kibitzbot.profile import ProjectProfile, WriteStage, effective_stage
from kibitzbot.profiles import load_profiles, missing_labels
from kibitzbot.store import JobStatus, Store

if TYPE_CHECKING:
    from kibitzbot.github import GitHubApp
    from kibitzbot.runtime.environment import CredentialStore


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

    replay = commands.add_parser(
        "replay", help="re-triage closed, fixed issues before and at their fix, and score it"
    )
    replay_commands = replay.add_subparsers(dest="replay_command", metavar="<command>")
    replay_run = replay_commands.add_parser(
        "run",
        help="select issues as samples, queue their pre-fix and post-fix runs in the Replay "
        "lane and run the queue (live jobs first; the Quota reserve applies)",
    )
    replay_run.add_argument("repo", metavar="<owner/name>")
    replay_run.add_argument("numbers", metavar="<number>", type=int, nargs="+")
    replay_run.add_argument(
        "--again", action="store_true", help="replay versions that already have a result"
    )
    replay_run.add_argument(
        "--candidate",
        type=Path,
        metavar="<directory>",
        help="run with the repository's profile in this directory (laid out like "
        "profiles_dir, all of it owned by root and not group or other writable) instead of "
        "the service's: a candidate profile, whose results are kept apart",
    )
    replay_run.set_defaults(handler=_replay_run)
    replay_report = replay_commands.add_parser(
        "report", help="Replay metrics per project and the detail of every run"
    )
    replay_report.add_argument("repo", metavar="<owner/name>", nargs="?")
    replay_report.set_defaults(handler=_replay_report)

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

    profile = commands.add_parser("profile", help="onboard repositories: Project profiles")
    profile_commands = profile.add_subparsers(dest="profile_command", metavar="<command>")
    draft = profile_commands.add_parser(
        "draft",
        help="read a repository's facts and write a profile draft, an Exec image skeleton "
        "and a facts report (read-only on GitHub)",
    )
    draft.add_argument("repo", metavar="<owner/name>")
    draft.add_argument(
        "--profiles-dir",
        type=Path,
        help="where to write (default: the config's profiles_dir, else ./profiles)",
    )
    draft.set_defaults(handler=_profile_draft)
    validate = profile_commands.add_parser(
        "validate",
        help="check every profile's format and that its mapped labels exist in the repository",
    )
    validate.add_argument(
        "--profiles-dir",
        type=Path,
        help="profiles to check (default: the config's profiles_dir, else ./profiles)",
    )
    validate.set_defaults(handler=_profile_validate)

    credentials = commands.add_parser(
        "credentials", help="the agy login in the run environment's credential store"
    )
    credential_commands = credentials.add_subparsers(
        dest="credentials_command", metavar="<command>"
    )
    install = credential_commands.add_parser(
        "install",
        help="copy an agy login into the store: from a sign-in volume, or from the token and "
        "user-scope files; the content is never shown",
    )
    source = install.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--from-volume",
        metavar="<volume>",
        help="HOME volume of a sign-in container (for example the one deploy/agy-login uses)",
    )
    source.add_argument(
        "--files",
        nargs=2,
        type=Path,
        metavar=("<token file>", "<user-scope file>"),
        help="agy's antigravity-oauth-token and credential-user-scope files",
    )
    install.set_defaults(handler=_credentials_install)
    credential_status = credential_commands.add_parser(
        "status", help="whether the store holds a login, and its fingerprint"
    )
    credential_status.set_defaults(handler=_credentials_status)

    webhook = commands.add_parser("webhook", help="the GitHub App's webhook (operator setup)")
    webhook_commands = webhook.add_subparsers(dest="webhook_command", metavar="<command>")
    set_url = webhook_commands.add_parser(
        "set-url",
        help="point the App's webhook at a URL, with the secret from [github] "
        "webhook_secret_file (never shown)",
    )
    set_url.add_argument("url", metavar="<https URL>")
    set_url.set_defaults(handler=_webhook_set_url)
    deliveries = webhook_commands.add_parser(
        "deliveries", help="recent deliveries of the App's webhook and their HTTP status"
    )
    deliveries.add_argument("--limit", type=int, default=20)
    deliveries.set_defaults(handler=_webhook_deliveries)
    redeliver = webhook_commands.add_parser("redeliver", help="ask GitHub to send a delivery again")
    redeliver.add_argument("delivery", metavar="<delivery id>", type=int)
    redeliver.set_defaults(handler=_webhook_redeliver)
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


def _optional_config(args: argparse.Namespace) -> Config | None:
    """The config when its file exists: onboarding commands also check formats without one."""
    return load_config(args.config) if args.config.exists() else None


def _profiles_dir(args: argparse.Namespace, config: Config | None) -> Path:
    if args.profiles_dir is not None:
        return args.profiles_dir
    return config.profiles_dir if config is not None else Path("profiles")


NO_READER = (
    "reading GitHub needs the service config (the App credentials in [github]); see --config"
)


def _reader(config: Config | None) -> GitHubApp | None:
    """The App, reading as ``kibitzbot.service.github_app`` decides; ``None`` without a
    config."""
    from kibitzbot.service import github_app

    return github_app(config) if config is not None else None


def _credential_store(config: Config) -> CredentialStore:
    from kibitzbot.runtime.environment import DockerBackend
    from kibitzbot.service import runtime_config

    if config.runner.kind != "container":
        raise ConfigError('credentials: the store belongs to [runner] kind = "container"')
    return DockerBackend(runtime_config(config)).credentials


def _credentials_install(args: argparse.Namespace) -> int:
    from kibitzbot.runtime.docker import DockerError

    store = _credential_store(_config(args))
    try:
        if args.from_volume is not None:
            store.install_from_volume(args.from_volume)
        else:
            store.install(*args.files)
    except (DockerError, OSError) as exc:
        print(f"kibitz: credentials not installed: {exc}", file=sys.stderr)
        return 1
    return _print_credential_status(store)


def _credentials_status(args: argparse.Namespace) -> int:
    return _print_credential_status(_credential_store(_config(args)))


def _print_credential_status(store: CredentialStore) -> int:
    fingerprint = store.fingerprint()
    if fingerprint is None:
        print(f"credentials: none in {store.volume}")
        return 1
    print(f"credentials: present in {store.volume} (sha256 {fingerprint[:12]})")
    return 0


def _app(args: argparse.Namespace) -> GitHubApp:
    from kibitzbot.service import github_app

    return github_app(_config(args))


def _webhook_set_url(args: argparse.Namespace) -> int:
    from kibitzbot.github import GitHubError

    if not args.url.startswith("https://"):
        print("kibitz: the webhook URL must be https://", file=sys.stderr)
        return 2
    config = _config(args)
    secret = config.github.webhook_secret_file.read_bytes().strip().decode()
    if not secret:
        print("kibitz: the webhook secret file is empty", file=sys.stderr)
        return 1
    try:
        hook = _app(args).set_webhook(args.url, secret)
    except GitHubError as exc:
        print(f"kibitz: {exc}", file=sys.stderr)
        return 1
    print(f"webhook: {hook.get('url')} ({hook.get('content_type')})")
    return 0


def _webhook_deliveries(args: argparse.Namespace) -> int:
    from kibitzbot.github import GitHubError

    try:
        deliveries = _app(args).webhook_deliveries(args.limit)
    except GitHubError as exc:
        print(f"kibitz: {exc}", file=sys.stderr)
        return 1
    for d in deliveries:
        event = d.get("event", "") + (f".{d['action']}" if d.get("action") else "")
        again = " (redelivery)" if d.get("redelivery") else ""
        print(f"{d['id']}  {d.get('delivered_at')}  {event}  {d.get('status_code')}{again}")
    return 0


def _webhook_redeliver(args: argparse.Namespace) -> int:
    from kibitzbot.github import GitHubError

    try:
        _app(args).redeliver(args.delivery)
    except GitHubError as exc:
        print(f"kibitz: {exc}", file=sys.stderr)
        return 1
    print(f"redelivery of {args.delivery} requested")
    return 0


def _profile_draft(args: argparse.Namespace) -> int:
    from kibitzbot.github import GitHubError
    from kibitzbot.onboarding import collect_facts, write_draft

    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        print("kibitz: expected <owner/name>", file=sys.stderr)
        return 2
    config = _optional_config(args)
    try:
        reader = _reader(config)
    except OSError as exc:
        print(f"kibitz: cannot read the App private key: {exc}", file=sys.stderr)
        return 1
    if reader is None:
        print(f"kibitz: {NO_READER}", file=sys.stderr)
        return 1
    try:
        facts = collect_facts(reader, args.repo, reader.read_source(args.repo))
    except GitHubError as exc:
        print(f"kibitz: {exc}", file=sys.stderr)
        return 1
    finally:
        reader.revoke_tokens()
        reader.close()
    try:
        files = write_draft(facts, _profiles_dir(args, config))
    except FileExistsError as exc:
        print(f"kibitz: {exc}; remove it to draft again", file=sys.stderr)
        return 1
    print(f"read {facts.repo} at {facts.commit} through {facts.source}")
    print(f"profile draft: {files.profile}")
    print(f"facts report:  {files.report}")
    kept = "" if files.image_written else " (already existed, kept)"
    print(f"Exec image:    {files.image}{kept}")
    print(
        "pending: label_map and reproduction_platforms (the draft fails validation until "
        "they are set), the Exec image toolchain and build_hints"
    )
    return 0


def _profile_validate(args: argparse.Namespace) -> int:
    from kibitzbot.github import GitHubError
    from kibitzbot.runtime.images import exec_image

    config = _optional_config(args)
    directory = _profiles_dir(args, config)
    loaded = load_profiles(directory)
    if not loaded.profiles and not loaded.errors:
        print(f"kibitz: no profiles in {directory}", file=sys.stderr)
        return 1
    failed = bool(loaded.errors)
    for error in loaded.errors:
        print(f"rejected: {error}")
    try:
        reader = _reader(config)
    except OSError as exc:
        print(f"kibitz: cannot read the App private key: {exc}", file=sys.stderr)
        return 1
    try:
        for profile in sorted(loaded.profiles.values(), key=lambda p: p.repo.casefold()):
            try:
                if reader is None:
                    raise GitHubError(NO_READER)
                source = reader.read_source(profile.repo)
                labels = reader.labels(profile.repo)
            except GitHubError as exc:
                print(f"rejected: {profile.repo}: cannot read its labels ({exc})")
                failed = True
                continue
            missing = missing_labels(profile, labels)
            if missing:
                print(
                    f"rejected: {profile.repo}: labels missing from repository: "
                    + ", ".join(missing)
                )
                failed = True
                continue
            image = exec_image(profile.exec_image, directory)
            built = (
                f"built from {image.definition.context}"
                if image.definition is not None
                else f"{profile.exec_image} used as is"
            )
            print(f"ok: {profile.repo}: labels checked through {source}; Exec image {built}")
    finally:
        if reader is not None:
            reader.revoke_tokens()
            reader.close()
    return 1 if failed else 0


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


def _replay_run(args: argparse.Namespace) -> int:
    from kibitzbot.github import GitHubError
    from kibitzbot.quota_guard import decision
    from kibitzbot.replay.clone import ReplayCloneError
    from kibitzbot.replay.report import VARIANT
    from kibitzbot.service import RunLockBusy, build_orchestrator, run_lock

    config = _config(args)
    try:
        orchestrator = build_orchestrator(config)
        candidate = None
        if args.candidate is not None:
            candidate = orchestrator.load_candidate(args.candidate, args.repo)
            snapshot = candidate.snapshot
            image = (
                f"Exec image definition {candidate.profile.exec_image}"
                f" (sha256 {snapshot.image_digest[:12]})"
                if snapshot.image_digest is not None
                else f"Exec image {candidate.profile.exec_image} used as is"
            )
            print(
                f"candidate profile {candidate.path} (sha256 {snapshot.profile_digest[:12]});"
                f" {image}"
            )
        queued: list[int] = []
        for number in args.numbers:
            sample, jobs = orchestrator.queue_replay(
                args.repo, number, again=args.again, candidate=candidate
            )
            queued += jobs
            if sample.excluded is not None:
                print(f"#{number}: excluded - {sample.excluded}")
            elif not jobs:
                print(f"#{number}: already replayed (use --again to run it again)")
            else:
                print(
                    f"#{number}: fix PR #{sample.fix_pr}; pre-fix {sample.pre_fix_commit},"
                    f" post-fix {sample.merge_commit}; queued jobs "
                    + ", ".join(str(j) for j in jobs)
                )
    except (ValueError, OSError, GitHubError, ReplayCloneError) as exc:
        print(f"kibitz: {exc}", file=sys.stderr)
        return 1
    try:
        with run_lock(config.lock_file, wait=False):
            orchestrator.recover()
            orchestrator.step()
    except RunLockBusy:
        print("queued; the running serve will execute the jobs")
        return 0
    store = orchestrator.store
    latest = store.latest_quota_reading()
    for job_id in queued:
        job = store.job(job_id)
        line = f"job {job.id} {job.repo}#{job.number} {VARIANT[job.kind]}: {job.status.value}"
        print(line + (f" - {job.result}" if job.result else ""))
        if job.status is not JobStatus.QUEUED:
            continue
        gate = decision(store, job.run_type, latest, datetime.now(UTC))
        if gate.allowed:
            continue
        at = latest.at.isoformat(timespec="seconds") if latest else "never"
        print(f"  held by the Quota reserve (R {job.run_type.reserve_ratio:.2f}; reading {at}):")
        for pool in gate.lines:
            left = "unknown" if pool.remaining is None else f"{pool.remaining:.2%}"
            print(
                f"    {pool.pool.value}: {left} left, needs {pool.required:.2%}"
                f" (reserve {pool.reserve:.2%} + c {pool.c * 100:.2f}pp)"
            )
    print(f"see: kibitz replay report {args.repo}")
    return 0


def _replay_report(args: argparse.Namespace) -> int:
    from kibitzbot.replay.report import render, score_candidate, score_project

    config = _config(args)
    store = Store(config.database)
    profiles = load_profiles(config.profiles_dir).profiles
    # Samples keep their profile's spelling of the repository, so a candidate's may differ
    # from the deployed profile's; both belong under the one repository.
    deployed = {s.repo.casefold(): s.repo for s in store.replay_samples(args.repo)}
    candidates = store.replay_candidates(args.repo)
    repos = sorted(deployed.keys() | {repo.casefold() for repo, _ in candidates})
    if not repos:
        print("no Replay samples" + (f" for {args.repo}" if args.repo else ""))
        return 0
    for key in repos:
        if key in deployed:
            profile = profiles.get(key)
            if profile is None:
                print(f"{deployed[key]}: no profile, cannot score the deployed profile's samples")
            else:
                print("\n".join(render(score_project(store, deployed[key], profile), store)))
        for repo, candidate in candidates:
            if repo.casefold() == key:
                print("\n".join(render(score_candidate(store, repo, candidate), store)))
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
    print(f"deliveries not yet routed: {store.pending_event_count()}")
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
    from kibitzbot.github import GitHubError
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
