"""Service configuration: one TOML file read by ``serve`` and the operator CLI.

Relative paths resolve against the directory holding the config file; ``~`` expands to the
service user's home. Secrets (App private key, webhook secret, Kuma push URL) stay in their
own files and only their locations appear here.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from kibitzbot.render import DEFAULT_EXPLANATION_LIMIT

DEFAULT_API_URL = "https://api.github.com"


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
    agy_home: Path
    """HOME of the ``agy usage --json`` quota reads; holds the agy credential file."""
    agy_command: tuple[str, ...] = ("agy",)
    read_interval: timedelta = timedelta(minutes=5)
    """Periodic quota reading, besides the readings around each run."""


@dataclass(frozen=True, slots=True)
class AlertsConfig:
    kuma_push_url_file: Path
    """File holding the Uptime Kuma push URL (a secret; mode 600)."""


@dataclass(frozen=True, slots=True)
class IndexConfig:
    reconcile_interval: timedelta = timedelta(hours=6)
    """How often ``serve`` reconciles the issue index with GitHub."""
    public_read_repos: tuple[str, ...] = ()
    """Public repositories without the App that the index reads anyway (e.g. for Replay)."""
    public_read_installation: int | None = None
    """Installation whose token reads ``public_read_repos`` (public data only, read-only)."""
    rate_floor: int = 1000
    """Index reads pause while GitHub reports fewer remaining requests than this (per
    rate-limit resource), until the budget resets."""


@dataclass(frozen=True, slots=True)
class Config:
    database: Path
    profiles_dir: Path
    clone_pool: Path
    """Directory of per-repository clones (``<owner>/<name>``) used as the live run source."""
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
    if "script" in runner_options:
        runner_options["script"] = file(runner, "script", "runner")
    port = _require(data, "port", int, "config") if "port" in data else 8787
    explanation_limit = DEFAULT_EXPLANATION_LIMIT
    if "explanation_limit" in data:
        explanation_limit = _require(data, "explanation_limit", int, "config")
        if explanation_limit < 1:
            raise ConfigError("config: 'explanation_limit' must be at least 1")
    quota = None
    if "quota" in data:
        table = _require(data, "quota", dict, "config")
        command = table.get("agy_command", ["agy"])
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) for part in command)
        ):
            raise ConfigError("quota: 'agy_command' must be a non-empty list of strings")
        quota = QuotaConfig(
            agy_home=file(table, "agy_home", "quota"),
            agy_command=tuple(command),
            read_interval=timedelta(seconds=float(table.get("read_interval_seconds", 300))),
        )
    alerts = None
    if "alerts" in data:
        table = _require(data, "alerts", dict, "config")
        alerts = AlertsConfig(kuma_push_url_file=file(table, "kuma_push_url_file", "alerts"))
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
        index=index,
    )


def _index_config(table: Any) -> IndexConfig:
    if not isinstance(table, dict):
        raise ConfigError("config: 'index' must be a table")
    hours = table.get("reconcile_hours", 6)
    if not isinstance(hours, int | float) or isinstance(hours, bool) or hours <= 0:
        raise ConfigError("index: 'reconcile_hours' must be a positive number")
    repos = table.get("public_read_repos", [])
    if not isinstance(repos, list) or not all(
        isinstance(r, str) and r.count("/") == 1 for r in repos
    ):
        raise ConfigError("index: 'public_read_repos' must be a list of 'owner/name'")
    installation = table.get("public_read_installation")
    if repos and (not isinstance(installation, int) or isinstance(installation, bool)):
        raise ConfigError(
            "index: 'public_read_repos' needs 'public_read_installation' (an installation id)"
        )
    floor = table.get("rate_floor", 1000)
    if not isinstance(floor, int) or isinstance(floor, bool) or floor < 0:
        raise ConfigError("index: 'rate_floor' must be a non-negative integer")
    return IndexConfig(
        reconcile_interval=timedelta(hours=float(hours)),
        public_read_repos=tuple(repos),
        public_read_installation=installation if repos else None,
        rate_floor=floor,
    )


def _require(table: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if key not in table:
        raise ConfigError(f"{where}: missing {key!r}")
    value = table[key]
    if not isinstance(value, kind) or isinstance(value, bool):
        raise ConfigError(f"{where}: {key!r} has the wrong type")
    return value
