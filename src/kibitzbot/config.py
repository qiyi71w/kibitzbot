"""Service configuration: one TOML file read by ``serve`` and the operator CLI.

Relative paths resolve against the directory holding the config file; ``~`` expands to the
service user's home. Secrets (App private key, webhook secret) stay in their own files and
only their locations appear here.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    )


def _require(table: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if key not in table:
        raise ConfigError(f"{where}: missing {key!r}")
    value = table[key]
    if not isinstance(value, kind) or isinstance(value, bool):
        raise ConfigError(f"{where}: {key!r} has the wrong type")
    return value
