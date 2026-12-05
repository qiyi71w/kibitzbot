"""Service configuration: one TOML file read by ``serve`` and the operator CLI.

Relative paths resolve against the directory holding the config file; ``~`` expands to the
service user's home. Secrets (App private key, webhook secret, Kuma push URL) stay in their
own files and only their locations appear here.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from kibitzbot.clone_pool import GITHUB_REMOTE
from kibitzbot.render import DEFAULT_EXPLANATION_LIMIT

DEFAULT_API_URL = "https://api.github.com"
PREFIX_PATTERN = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*")
"""``[runner] prefix``: a component of a Docker image name (the run environment names its
images ``<prefix>-<name>``), which also makes a valid container, network and volume name.
Lowercase only, so two instances cannot differ in case alone."""


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class GitHubConfig:
    app_id: str
    private_key_file: Path
    webhook_secret_file: Path
    api_url: str = DEFAULT_API_URL
    app_slug: str = "kibitzbot"
    """The App's slug: its bot account is ``<slug>[bot]`` and ``@<slug>`` mentions it."""
    public_read_installation: int | None = None
    """Installation whose token reads repositories the App is not installed on (their public
    data, read-only). ``None``: such repositories cannot be read (fail closed)."""

    @property
    def bot_login(self) -> str:
        return f"{self.app_slug}[bot]"


@dataclass(frozen=True, slots=True)
class ShadowConfig:
    repo: str
    """Private repository receiving Drafts."""
    operator: str
    """The only GitHub login whose replies under a Draft count as reviews."""


@dataclass(frozen=True, slots=True)
class RunnerConfig:
    kind: str
    """Phase runner implementation; see ``kibitzbot.service.RUNNER_FACTORIES``."""
    options: dict[str, Any]


@dataclass(frozen=True, slots=True)
class QuotaConfig:
    agy_home: Path | None
    """HOME of host ``agy usage --json`` quota reads; holds the agy credential file.
    ``None`` with the container reader."""
    agy_command: tuple[str, ...] = ("agy",)
    read_interval: timedelta = timedelta(minutes=5)
    """Periodic quota reading, besides the readings around each run."""
    reader: str = "host"
    """``host``: ``agy_command`` in ``agy_home``; ``container``: a Harness container on the
    run environment's credential store (``[runner] kind = "container"``), so the login
    exists only there."""


@dataclass(frozen=True, slots=True)
class AlertsConfig:
    kuma_push_url_file: Path
    """File holding the Uptime Kuma push URL (a secret; mode 600)."""


@dataclass(frozen=True, slots=True)
class RetentionConfig:
    """Retention periods. What is swept is the run environment's own state directory
    (``[runner] state_dir`` of the container runner): its session store and run records."""

    session_after_close: timedelta = timedelta(days=30)
    """How long an issue's agy conversation files are kept after the issue was closed."""
    agy_logs: timedelta = timedelta(days=14)
    """How long agy logs (they hold the account e-mail) are kept in the run records."""


@dataclass(frozen=True, slots=True)
class IndexConfig:
    reconcile_interval: timedelta = timedelta(hours=6)
    """How often ``serve`` reconciles the issue index with GitHub."""
    rate_floor: int = 1000
    """Index reads pause while GitHub reports fewer remaining requests than this (per
    rate-limit resource), until the budget resets."""


@dataclass(frozen=True, slots=True)
class Config:
    database: Path
    profiles_dir: Path
    clone_pool: Path
    """Directory of per-repository bare clones (``<owner>/<name>``), the live run source;
    kept in the Orchestrator's own state directory."""
    github: GitHubConfig
    shadow: ShadowConfig
    runner: RunnerConfig
    port: int = 8787
    poll_seconds: float = 30.0
    """How often ``serve`` rechecks the queue when no webhook wakes it."""
    explanation_limit: int = DEFAULT_EXPLANATION_LIMIT
    """Characters of agent-written text kept per comment section."""
    quota: QuotaConfig | None = None
    """``None``: no quota reads, so runs under the Quota reserve never start."""
    alerts: AlertsConfig | None = None
    """``None``: alerts are only logged and no heartbeat is pushed."""
    heartbeat_seconds: float = 300.0
    clone_remote: str = GITHUB_REMOTE
    """Where the clone pool fetches from: ``{repo}`` becomes ``<owner>/<name>``. A value
    without ``://`` is a local path (tests and local end-to-end runs)."""
    retention: RetentionConfig = RetentionConfig()
    index: IndexConfig = IndexConfig()

    @property
    def lock_file(self) -> Path:
        return self.database.with_name(self.database.name + ".lock")


def load_config(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    base = path.resolve().parent

    def file(table: dict[str, Any], key: str, where: str) -> Path:
        value = _require(table, key, str, where)
        resolved = Path(value).expanduser()
        return resolved if resolved.is_absolute() else base / resolved

    github = _require(data, "github", dict, "config")
    shadow = _require(data, "shadow", dict, "config")
    runner = _require(data, "runner", dict, "config")
    runner_options = {k: v for k, v in runner.items() if k != "kind"}
    for key in ("script", "state_dir"):
        if key in runner_options:
            runner_options[key] = file(runner, key, "runner")
    if "prefix" in runner_options:
        prefix = runner_options["prefix"]
        if not isinstance(prefix, str) or not PREFIX_PATTERN.fullmatch(prefix):
            raise ConfigError(
                f"runner: 'prefix' must be lowercase letters and digits, optionally joined by "
                f"'.', '_', '__' or '-' (a Docker image name component); got {prefix!r}"
            )
    port = _require(data, "port", int, "config") if "port" in data else 8787
    explanation_limit = DEFAULT_EXPLANATION_LIMIT
    if "explanation_limit" in data:
        explanation_limit = _require(data, "explanation_limit", int, "config")
        if explanation_limit < 1:
            raise ConfigError("config: 'explanation_limit' must be at least 1")
    quota = None
    if "quota" in data:
        table = _require(data, "quota", dict, "config")
        reader = table.get("reader", "host")
        if reader not in ("host", "container"):
            raise ConfigError('quota: \'reader\' must be "host" or "container"')
        command = table.get("agy_command", ["agy"])
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) for part in command)
        ):
            raise ConfigError("quota: 'agy_command' must be a non-empty list of strings")
        if reader == "container" and ("agy_home" in table or "agy_command" in table):
            raise ConfigError(
                "quota: 'agy_home' and 'agy_command' belong to the host reader; the container "
                "reader uses the run environment's credential store"
            )
        quota = QuotaConfig(
            agy_home=file(table, "agy_home", "quota") if reader == "host" else None,
            agy_command=tuple(command),
            read_interval=timedelta(seconds=float(table.get("read_interval_seconds", 300))),
            reader=reader,
        )
    alerts = None
    if "alerts" in data:
        table = _require(data, "alerts", dict, "config")
        alerts = AlertsConfig(kuma_push_url_file=file(table, "kuma_push_url_file", "alerts"))
    clone_remote = GITHUB_REMOTE
    if "clone_remote" in data:
        clone_remote = _require(data, "clone_remote", str, "config")
        if "{repo}" not in clone_remote:
            raise ConfigError("config: 'clone_remote' must contain '{repo}'")
        if "://" not in clone_remote:
            local = Path(clone_remote).expanduser()
            clone_remote = str(local if local.is_absolute() else base / local)
    retention = RetentionConfig()
    if "retention" in data:
        table = _require(data, "retention", dict, "config")
        if "state_dir" in table:
            raise ConfigError(
                "retention: 'state_dir' is not a setting; the run environment's state "
                "directory ([runner] state_dir) is swept"
            )
        days = {}
        for key in ("session_days", "agy_log_days"):
            if key in table:
                value = _require(table, key, (int, float), "retention")
                if value <= 0:
                    raise ConfigError(f"retention: {key!r} must be positive")
                days[key] = timedelta(days=value)
        retention = RetentionConfig(
            session_after_close=days.get("session_days", retention.session_after_close),
            agy_logs=days.get("agy_log_days", retention.agy_logs),
        )
    index = _index_config(data.get("index", {}))
    return Config(
        database=file(data, "database", "config"),
        profiles_dir=file(data, "profiles_dir", "config"),
        clone_pool=file(data, "clone_pool", "config"),
        github=GitHubConfig(
            app_id=str(_require(github, "app_id", (int, str), "github")),
            private_key_file=file(github, "private_key_file", "github"),
            webhook_secret_file=file(github, "webhook_secret_file", "github"),
            api_url=github.get("api_url", DEFAULT_API_URL).rstrip("/"),
            app_slug=github.get("app_slug", "kibitzbot"),
            public_read_installation=_installation(github),
        ),
        shadow=ShadowConfig(
            repo=_require(shadow, "repo", str, "shadow"),
            operator=_require(shadow, "operator", str, "shadow"),
        ),
        runner=RunnerConfig(kind=_require(runner, "kind", str, "runner"), options=runner_options),
        port=port,
        poll_seconds=float(data.get("poll_seconds", 30.0)),
        explanation_limit=explanation_limit,
        quota=quota,
        alerts=alerts,
        heartbeat_seconds=float(data.get("heartbeat_seconds", 300.0)),
        clone_remote=clone_remote,
        retention=retention,
        index=index,
    )


def _index_config(table: Any) -> IndexConfig:
    if not isinstance(table, dict):
        raise ConfigError("config: 'index' must be a table")
    hours = table.get("reconcile_hours", 6)
    if not isinstance(hours, int | float) or isinstance(hours, bool) or hours <= 0:
        raise ConfigError("index: 'reconcile_hours' must be a positive number")
    floor = table.get("rate_floor", 1000)
    if not isinstance(floor, int) or isinstance(floor, bool) or floor < 0:
        raise ConfigError("index: 'rate_floor' must be a non-negative integer")
    return IndexConfig(reconcile_interval=timedelta(hours=float(hours)), rate_floor=floor)


def _installation(github: dict[str, Any]) -> int | None:
    value = github.get("public_read_installation")
    if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
        raise ConfigError("github: 'public_read_installation' must be an installation id")
    return value


def _require(table: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if key not in table:
        raise ConfigError(f"{where}: missing {key!r}")
    value = table[key]
    if not isinstance(value, kind) or isinstance(value, bool):
        raise ConfigError(f"{where}: {key!r} has the wrong type")
    return value
