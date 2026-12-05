"""The containers, networks and files of one run (ADR 0003, ADR 0006).

Per run, all named ``<prefix>-<role>-<run id>`` and removed when the run ends:

```text
Harness network (internal)                   Exec network (internal)
  agy        Harness container                 exec   Exec container (worktree, cache)
  mcp        relay to the Orchestrator's       xproxy egress proxy: package
             MCP socket (alias kibitz-mcp)            repositories of the image
  hproxy     egress proxy: agy's API hosts            (alias egress-proxy)
             (alias egress-proxy)
```

Only the two proxies are also attached to the default bridge. The Harness container
holds the credential and the issue's conversation; the Exec container holds neither.
Neither container gets the Docker socket. The MCP server runs in the Orchestrator and
executes commands with ``docker exec`` in the Exec container. The right-hand side alone is
an ``ExecSandbox``; a Replay re-run of claimed commands starts one around a clean worktree.

On the host, ``StateLayout`` keeps the persistent stores (credential, conversations,
shared caches, run records) and each run's scratch directory (worktree, HOME, agy log),
which is deleted at the end of the run.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kibitzbot.harness.agy import DEFAULT_PRINT_TIMEOUTS, AgyHarness, QuotaReading
from kibitzbot.phases import ErrorKind, Phase
from kibitzbot.runtime import images, settings
from kibitzbot.runtime.cleanup import CacheStore, ImagePruner
from kibitzbot.runtime.docker import CONTAINER_UID, MANAGED_LABEL, Docker, DockerError, Helper
from kibitzbot.runtime.execution import (
    KILL_GRACE,
    Captured,
    CommandRunner,
    ExecLimits,
    capture,
    exec_command_tool,
    mark_timeout,
    timeout_argv,
)
from kibitzbot.runtime.images import ExecImage
from kibitzbot.runtime.mcp import McpServer, McpTool

if TYPE_CHECKING:
    from kibitzbot.context import ExecImages
    from kibitzbot.profile import ProjectProfile
    from kibitzbot.runtime.phase_runner import RerunSpec, RunSpec

log = logging.getLogger(__name__)

HARNESS_EGRESS = (
    "daily-cloudcode-pa.googleapis.com",
    "oauth2.googleapis.com",
    "www.googleapis.com",
)
"""Hosts agy needs for model calls, the eligibility check and token refresh."""

PROXY_ALIAS = "egress-proxy"
MCP_ALIAS = "kibitz-mcp"
PROXY_PORT = 3128
RELAY_PORT = 8080
LOG_MOUNT = "/out"
CACHE_MOUNT = "/cache"
SOCKET_PARENT = Path("/tmp")  # noqa: S108 - holds only private (0700) per-run directories
"""Parent of each run's MCP socket directory. The socket's address has to fit AF_UNIX's
limit (``mcp.MAX_SOCKET_PATH``), which a path under the state directory or under
``TMPDIR`` need not; this one is short and fixed whatever either of them is."""

CREDENTIAL_NAME = "antigravity-oauth-token"
SCOPE_NAME = "credential-user-scope"


@dataclass(frozen=True, slots=True)
class Resources:
    memory: str = "4g"
    cpus: float = 2.0
    pids: int = 512

    def args(self) -> list[str]:
        return ["--memory", self.memory, "--cpus", f"{self.cpus:g}", "--pids-limit", str(self.pids)]


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    state_dir: Path
    """Persistent stores and per-run scratch space (see ``StateLayout``)."""
    profiles_dir: Path
    """Profiles and, under ``images/``, the Exec image definitions."""
    docker: Docker = field(default_factory=Docker)
    container_runtime: str | None = None
    """OCI runtime for both containers (``runsc`` for gVisor); ``None`` = daemon default."""
    prefix: str = images.DEFAULT_PREFIX
    """Names everything the instance creates on the daemon (containers, networks, store
    volumes, images); instances sharing a daemon need different prefixes."""
    harness_egress: tuple[str, ...] = HARNESS_EGRESS
    harness_resources: Resources = Resources()
    exec_resources: Resources = Resources(pids=1024)
    exec_limits: ExecLimits = field(default_factory=ExecLimits)
    print_timeouts: Mapping[Phase, float] = field(
        default_factory=lambda: dict(DEFAULT_PRINT_TIMEOUTS)
    )
    cache_max_bytes: int = 20 * 1024**3
    image_prune_interval: timedelta = timedelta(days=1)
    shared_group: bool = False
    """The Orchestrator and the Docker daemon run as different host users (ADR 0003): the
    rootless daemon's user owns the daemon, the Orchestrator's user is in that user's group
    and owns the run area, which it creates group-writable (umask 007, set-group-ID state
    directory). The containers that use those host paths join the group (``--group-add 0``:
    gid 0 of the daemon's user namespace is the daemon user's group) instead of being given
    the files, which the daemon could not take over. ``False``: one user runs both."""
    upstream_proxy: str | None = None
    """HTTP proxy (``http://host:port``) the per-run egress proxies reach their allowed hosts
    through, for example the host's allowlist proxy when the daemon's user may only connect
    to that; ``None``: they connect directly."""


@dataclass(frozen=True, slots=True)
class StateLayout:
    root: Path

    @property
    def credentials(self) -> Path:
        return self.root / "credentials"

    @property
    def sessions(self) -> Path:
        return self.root / "sessions"

    @property
    def caches(self) -> Path:
        return self.root / "cache"

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    @property
    def records(self) -> Path:
        return self.root / "records"

    @property
    def image_prune_stamp(self) -> Path:
        return self.root / "image-prune.json"


def session_key(mode: str, repo: str, number: int) -> str:
    """Directory of one issue's conversation files in the session store."""
    owner, name = repo.split("/", 1)
    return f"{mode}/{owner}/{name}/{number}"


@dataclass(frozen=True, slots=True)
class CredentialStore:
    """The persistent agy credential, owned by the container user.

    Mounted writable into every Harness container, so a refresh agy writes back lands
    here. The Orchestrator copies the credential in once and afterwards only compares
    fingerprints; it never reads the content back.
    """

    layout: StateLayout
    docker: Docker
    helper: Helper
    volume: str

    def ensure_volume(self) -> None:
        self.docker.ensure_bind_volume(self.volume, self.layout.credentials)

    def install(self, token: Path, scope: Path) -> None:
        """Copy an agy login (token file and user-scope file) into the store."""
        self.ensure_volume()
        self.helper.write_files(
            self.volume,
            {CREDENTIAL_NAME: (token.read_bytes(), 0o600), SCOPE_NAME: (scope.read_bytes(), 0o600)},
        )

    def install_from_volume(self, source: str) -> None:
        """Copy an agy login from the HOME volume of a sign-in container into the store,
        inside a helper container: the credential never passes through the host."""
        if not self.docker.exists("volume", source):
            raise DockerError(f"no volume {source}")
        self.ensure_volume()
        copies = (
            (settings.CREDENTIAL_FILE, CREDENTIAL_NAME),
            (settings.SCOPE_FILE, SCOPE_NAME),
        )
        uid = CONTAINER_UID
        self.helper.run(
            "set -e; "
            + "; ".join(
                f"install -o {uid} -g {uid} -m 600 /src/{src} /m/{name}" for src, name in copies
            ),
            [(source, "/src"), (self.volume, "/m")],
        )

    def fingerprint(self) -> str | None:
        """``None`` when the store holds no credential (or does not exist yet: mounting a
        missing volume would create an unbound one that ``install`` then rejects)."""
        if not self.docker.exists("volume", self.volume):
            return None
        return self.helper.sha256(self.volume, CREDENTIAL_NAME)


def docker_exec_runner(docker: Docker, container: str) -> CommandRunner:
    """Runs a command as the container user in the Exec container, under ``timeout``."""

    def run(command: str, cwd: str, timeout: int, cap: int) -> Captured:
        workdir = settings.WORKDIR if cwd == "." else f"{settings.WORKDIR}/{cwd}"
        argv = [
            docker.binary,
            "exec",
            "--user",
            str(CONTAINER_UID),
            "--workdir",
            workdir,
            container,
            *timeout_argv(command, timeout),
        ]
        captured = capture(
            argv, cwd=None, deadline=timeout + KILL_GRACE + 30, cap=cap, env=docker.client_env()
        )
        return mark_timeout(captured, timeout)

    return run


def hardening(shared_group: bool = False) -> list[str]:
    """``docker run`` options every kibitzbot container gets; ``shared_group`` adds the
    group of the run area for the containers that use its host paths."""
    group = ["--group-add", "0"] if shared_group else []
    return [
        "--user",
        str(CONTAINER_UID),
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--label",
        f"{MANAGED_LABEL}=true",
        *group,
    ]


def runtime_args(config: RuntimeConfig) -> list[str]:
    runtime = config.container_runtime
    return ["--runtime", runtime] if runtime else []


def container_address(docker: Docker, name: str, network: str) -> str:
    """The IP address of container ``name`` on ``network``."""
    return docker.text(
        "inspect",
        "--format",
        f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}',
        name,
    )


def host_args(hosts: Mapping[str, str]) -> list[str]:
    """``--add-host`` for each alias -> address. A run's containers find the proxy and the MCP
    relay through ``/etc/hosts``, not Docker's embedded DNS: under gVisor on a rootless
    daemon that resolver is unreachable from inside the sandbox."""
    return [arg for alias, ip in hosts.items() for arg in ("--add-host", f"{alias}:{ip}")]


def start_proxy(
    config: RuntimeConfig, infra_image: str, name: str, network: str, allow: Sequence[str]
) -> str:
    """An egress proxy on ``network`` (alias ``egress-proxy``) that only reaches ``allow``;
    returns its address on ``network``."""
    docker = config.docker
    docker(
        "run",
        "--detach",
        "--name",
        name,
        "--network",
        network,
        "--network-alias",
        PROXY_ALIAS,
        *hardening(),
        "--env",
        f"PROXY_ALLOW={','.join(allow)}",
        "--env",
        f"PROXY_PORT={PROXY_PORT}",
        *(["--env", f"PROXY_UPSTREAM={config.upstream_proxy}"] if config.upstream_proxy else []),
        infra_image,
        "/app/proxy.py",
    )
    address = container_address(docker, name, network)
    docker("network", "connect", "bridge", name)
    wait_log(docker, name, '"event": "start"')
    return address


def harness_args(
    config: RuntimeConfig,
    *,
    name: str,
    network: str,
    image: str,
    home: Path,
    credentials: str | None,
    hosts: Mapping[str, str],
    no_proxy: str = "localhost,127.0.0.1",
    mounts: Sequence[str] = (),
) -> list[str]:
    """``docker run`` arguments of a Harness container, up to its image: HOME from ``home``,
    the credential store's two files mounted writable (a refreshed token lands in the store;
    ``None``: no login), egress only through the proxy on ``network`` (``hosts``: the run's
    aliases, see ``host_args``), plus ``mounts``."""
    container_home = settings.CONTAINER_HOME
    proxy = f"http://{PROXY_ALIAS}:{PROXY_PORT}"
    login = (
        [
            f"type=volume,src={credentials},dst={container_home}/{settings.CREDENTIAL_FILE},"
            f"volume-subpath={CREDENTIAL_NAME}",
            f"type=volume,src={credentials},dst={container_home}/{settings.SCOPE_FILE},"
            f"volume-subpath={SCOPE_NAME}",
        ]
        if credentials is not None
        else []
    )
    all_mounts = [f"type=bind,src={home.resolve()},dst={container_home}", *login, *mounts]
    args = [
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        network,
        *hardening(config.shared_group),
        *config.harness_resources.args(),
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=512m",  # noqa: S108 - the container's private tmpfs
        *runtime_args(config),
        *host_args(hosts),
        "--env",
        "AGY_CLI_DISABLE_AUTO_UPDATE=true",
    ]
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        args += ["--env", f"{key}={proxy}"]
    args += ["--env", f"NO_PROXY={no_proxy}", "--env", f"no_proxy={no_proxy}"]
    for mount in all_mounts:
        args += ["--mount", mount]
    return [*args, image]


def launcher(
    docker: Docker, args: Sequence[str], spec: Path, log_dir: Path, tee_dir: Path
) -> tuple[str, ...]:
    """``agy_command`` for ``AgyHarness``: ``kibitzbot.runtime.launch`` running ``docker
    <args>``, with its spec written to ``spec``."""
    spec.write_text(
        json.dumps(
            {
                "docker": [docker.binary, *args],
                "env": docker.client_env(),
                "log_dir": str(log_dir),
                "log_mount": LOG_MOUNT,
                "tee_dir": str(tee_dir),
            }
        )
    )
    return (sys.executable, "-m", "kibitzbot.runtime.launch", str(spec))


def wait_running(docker: Docker, names: Sequence[str], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    for name in names:
        while True:
            state = docker(
                "inspect", "--format", "{{.State.Running}}", name, check=False
            ).stdout.strip()
            if state == b"true":
                break
            if time.monotonic() > deadline:
                raise DockerError(f"container {name} did not start")
            time.sleep(0.2)


def wait_log(docker: Docker, name: str, marker: str, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while marker not in docker("logs", name, check=False).stdout.decode(errors="replace"):
        if time.monotonic() > deadline:
            raise DockerError(f"container {name} did not become ready")
        time.sleep(0.2)


def pin_customization_dirs(worktree: Path) -> None:
    """Make each of ``settings.WORKSPACE_CUSTOMIZATION_DIRS`` in ``worktree`` an empty, real
    directory; called before any container of the run gets the worktree.

    Whatever the checkout has under those names (a symbolic link, a file, a directory with
    content) is removed without following a link or reading anything. The mount target is
    then the directory itself: Docker resolves a link at a mount target inside the
    container and would cover its target instead (``/home/agy``, for example)."""
    for name in settings.WORKSPACE_CUSTOMIZATION_DIRS:
        path = worktree / name
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            path.mkdir()
            continue
        if stat.S_ISDIR(mode):
            if next(os.scandir(path), None) is None:
                continue
            shutil.rmtree(path)
        else:
            path.unlink()
        path.mkdir()


def worktree_mounts(worktree: Path) -> list[str]:
    """``--mount`` values putting ``worktree`` at ``/work`` with an empty read-only tmpfs on
    each workspace customization directory (see ``pin_customization_dirs``).

    Used by both the Harness and the Exec container. In each, those directories are mount
    points of the container's own mount namespace, so nothing there can remove, rename or
    fill them (``EBUSY``, ``EROFS``): agy finds no hook, MCP server, rule, skill or plugin of
    the checkout's, neither at start nor written during the run."""
    return [
        f"type=bind,src={worktree.resolve()},dst={settings.WORKDIR}",
        *(
            f"type=tmpfs,dst={settings.WORKDIR}/{name},readonly"
            for name in settings.WORKSPACE_CUSTOMIZATION_DIRS
        ),
    ]


class ExecSandbox:
    """An Exec container around one worktree: its internal network, the egress proxy for
    the image's package repositories and the container itself (ADR 0006).

    Part of every run environment; started on its own for the Replay re-run of claimed
    commands. ``close`` removes the containers and the network.
    """

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        run_id: str,
        worktree: Path,
        infra_image: str,
        exec_image: ExecImage,
        cache_dir: Path,
    ) -> None:
        self.config = config
        self.worktree = worktree
        self._infra_image = infra_image
        self._exec_image = exec_image
        self._cache_dir = cache_dir
        p = config.prefix
        self.network = f"{p}-e-{run_id}"
        self.names = {role: f"{p}-{role}-{run_id}" for role in ("exec", "xproxy")}

    def start(self) -> None:
        d = self.config.docker
        d("network", "create", "--internal", "--label", f"{MANAGED_LABEL}=true", self.network)
        env = ["--env", "HOME=/tmp", "--env", "NO_PROXY=localhost,127.0.0.1"]
        # In the shared-group layout the worktree's owner is not the container user, and git
        # refuses a repository owned by another user unless it is trusted.
        env += ["--env", "GIT_CONFIG_COUNT=1", "--env", "GIT_CONFIG_KEY_0=safe.directory"]
        env += ["--env", f"GIT_CONFIG_VALUE_0={settings.WORKDIR}"]
        hosts: dict[str, str] = {}
        if self._exec_image.egress:
            hosts[PROXY_ALIAS] = start_proxy(
                self.config,
                self._infra_image,
                self.names["xproxy"],
                self.network,
                self._exec_image.egress,
            )
            proxy = f"http://{PROXY_ALIAS}:{PROXY_PORT}"
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                env += ["--env", f"{key}={proxy}"]
        d(
            "run",
            "--detach",
            "--name",
            self.names["exec"],
            "--network",
            self.network,
            *hardening(self.config.shared_group),
            *self.config.exec_resources.args(),
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev,size=2g",  # noqa: S108 - the container's private tmpfs
            *runtime_args(self.config),
            *host_args(hosts),
            *env,
            *(arg for mount in worktree_mounts(self.worktree) for arg in ("--mount", mount)),
            "--mount",
            f"type=bind,src={self._cache_dir.resolve()},dst={CACHE_MOUNT}",
            "--entrypoint",
            "sleep",
            self._exec_image.ref,
            "infinity",
        )
        wait_running(d, [self.names["exec"]])

    def runner(self) -> CommandRunner:
        return docker_exec_runner(self.config.docker, self.names["exec"])

    def run(self, command: str, cwd: str) -> Captured:
        """Run one command like ``exec_command`` does, with the longest allowed timeout."""
        limits = self.config.exec_limits
        return self.runner()(command, cwd, limits.max_timeout, limits.output_cap)

    @property
    def image_ref(self) -> str:
        return self._exec_image.ref

    def close(self) -> None:
        self.config.docker.remove_containers(self.names.values())
        self.config.docker.remove_networks([self.network])


class RunEnvironment:
    """Containers, networks and MCP server of one run; ``close`` removes all of them."""

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        run_id: str,
        run_dir: Path,
        record_dir: Path,
        harness_image: str,
        infra_image: str,
        exec_image: ExecImage,
        cache_dir: Path,
        credentials: CredentialStore,
        sessions_volume: str,
        session_dir: str,
        web_search: bool,
        extra_tools: Sequence[McpTool] = (),
    ) -> None:
        self.config = config
        self.run_id = run_id
        self.run_dir = run_dir
        self.record_dir = record_dir
        self.web_search = web_search
        self.agent = f"kibitz-{run_id}"
        self._docker = config.docker
        self._harness_image = harness_image
        self._infra_image = infra_image
        self._credentials = credentials
        self._sessions_volume = sessions_volume
        self._session_dir = session_dir
        self._extra_tools = extra_tools
        self._cache_dir = cache_dir
        self.mcp_dir: Path | None = None
        """Host directory of the run's MCP socket, from ``start`` until ``close``."""
        self.exec = ExecSandbox(
            config,
            run_id=run_id,
            worktree=self.worktree,
            infra_image=infra_image,
            exec_image=exec_image,
            cache_dir=cache_dir,
        )
        p = config.prefix
        self.harness_network = f"{p}-h-{run_id}"
        self.exec_network = self.exec.network
        self.names = {
            **{role: f"{p}-{role}-{run_id}" for role in ("agy", "mcp", "hproxy")},
            **self.exec.names,
        }
        self.mcp: McpServer | None = None
        self._credential_before: str | None = None
        self._hosts: dict[str, str] = {}

    # Paths of the run's scratch directory.
    @property
    def worktree(self) -> Path:
        return self.run_dir / "work"

    @property
    def home(self) -> Path:
        return self.run_dir / "home"

    @property
    def log_dir(self) -> Path:
        return self.run_dir / "out"

    @property
    def launcher_home(self) -> Path:
        return self.run_dir / "launcher"

    @property
    def exec_record(self) -> Path:
        return self.record_dir / "exec.jsonl"

    @property
    def mcp_journal(self) -> Path:
        return self.record_dir / "mcp.jsonl"

    @property
    def tee_dir(self) -> Path:
        return self.record_dir

    def start(self, helper: Helper) -> None:
        """Bring up the run after its worktree exists in ``worktree``."""
        for path in (self.home, self.log_dir, self.launcher_home):
            path.mkdir(parents=True, exist_ok=True)
        # The MCP socket lives in a private directory (0700) of its own under the short
        # SOCKET_PARENT, so its address fits AF_UNIX's limit (McpServer checks it); only its
        # inner directory is mounted into the relay container. With a shared group the
        # daemon resolves that mount as another user: the group may pass through (0710).
        self.mcp_dir = Path(tempfile.mkdtemp(prefix="kibitz-mcp-", dir=SOCKET_PARENT))
        if self.config.shared_group:
            os.chown(self.mcp_dir, -1, self.config.state_dir.stat().st_gid)
            self.mcp_dir.chmod(0o710)
        socket_dir = self.mcp_dir / "sock"
        socket_dir.mkdir()
        # Explicitly: with a shared group the process umask (007) would drop the search bit
        # the relay container needs.
        socket_dir.chmod(0o711)
        token = secrets.token_urlsafe(32)
        tools = [
            exec_command_tool(self.exec.runner(), self.exec_record, self.config.exec_limits),
            *self._extra_tools,
        ]
        mcp_url = f"http://{MCP_ALIAS}:{RELAY_PORT}/mcp/{self.run_id}"
        files = settings.home_files(
            mcp_url=mcp_url,
            mcp_token=token,
            mcp_tools=[t.name for t in tools],
            agent=self.agent,
            web_search=self.web_search,
        )
        pin_customization_dirs(self.worktree)
        helper.own(self.run_dir, ["work", "out", "home"])
        helper.own(self._cache_dir.parent, [self._cache_dir.name])
        helper.write_files(self.home, files)
        helper.make_dirs(self.home, [str(Path(settings.SCOPE_FILE).parent)])
        helper.make_dirs(
            self._sessions_volume,
            [f"{self._session_dir}/conversations", f"{self._session_dir}/brain"],
        )
        self.mcp = McpServer(
            run_id=self.run_id,
            token=token,
            socket_path=socket_dir / "mcp.sock",
            journal=self.mcp_journal,
            tools=tools,
        )
        self.mcp.start()
        self._credential_before = self._credentials.fingerprint()
        d = self._docker
        d(
            "network",
            "create",
            "--internal",
            "--label",
            f"{MANAGED_LABEL}=true",
            self.harness_network,
        )
        self._hosts[PROXY_ALIAS] = start_proxy(
            self.config,
            self._infra_image,
            self.names["hproxy"],
            self.harness_network,
            self.config.harness_egress,
        )
        d(
            "run",
            "--detach",
            "--name",
            self.names["mcp"],
            "--network",
            self.harness_network,
            "--network-alias",
            MCP_ALIAS,
            *hardening(self.config.shared_group),
            "--mount",
            f"type=bind,src={socket_dir},dst=/sock",
            "--env",
            "RELAY_SOCKET=/sock/mcp.sock",
            "--env",
            f"RELAY_PORT={RELAY_PORT}",
            self._infra_image,
            "/app/relay.py",
        )
        self._hosts[MCP_ALIAS] = container_address(d, self.names["mcp"], self.harness_network)
        self.exec.start()
        wait_log(d, self.names["mcp"], "relay ready")

    def agy_command(self) -> tuple[str, ...]:
        """``agy_command`` for ``AgyHarness``: the launcher with this run's spec."""
        home = settings.CONTAINER_HOME
        sessions = self._sessions_volume
        args = harness_args(
            self.config,
            name=self.names["agy"],
            network=self.harness_network,
            image=self._harness_image,
            home=self.home,
            credentials=self._credentials.volume,
            hosts=self._hosts,
            no_proxy=f"{MCP_ALIAS},localhost,127.0.0.1",
            mounts=[
                *worktree_mounts(self.worktree),
                f"type=bind,src={self.log_dir.resolve()},dst={LOG_MOUNT}",
                f"type=volume,src={sessions},dst={home}/{settings.CONVERSATIONS_DIR},"
                f"volume-subpath={self._session_dir}/conversations",
                f"type=volume,src={sessions},dst={home}/{settings.BRAIN_DIR},"
                f"volume-subpath={self._session_dir}/brain",
            ],
        )
        return launcher(
            self._docker, args, self.run_dir / "launch.json", self.log_dir, self.tee_dir
        )

    def mcp_initialized(self) -> bool:
        return self.mcp is not None and self.mcp.initialized()

    def evidence(self) -> dict[str, Any]:
        """Egress decisions of both proxies, the images used and whether agy wrote back a
        refreshed credential (fingerprints only)."""
        proxies: dict[str, list[dict[str, Any]]] = {}
        for role in ("hproxy", "xproxy"):
            out = self._docker("logs", self.names[role], check=False).stdout.decode(
                errors="replace"
            )
            proxies[role] = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        after = self._credentials.fingerprint()
        return {
            "proxies": proxies,
            "images": {
                "harness": self._harness_image,
                "infra": self._infra_image,
                "exec": self.exec.image_ref,
            },
            "credential": {
                "present": after is not None,
                "written_back": after != self._credential_before,
            },
        }

    def close(self) -> None:
        if self.mcp is not None:
            self.mcp.close()
        self._docker.remove_containers(self.names.values())
        self._docker.remove_networks([self.harness_network, self.exec_network])
        if self.mcp_dir is not None:
            for directory in (self.mcp_dir / "sock", self.mcp_dir):
                with contextlib.suppress(FileNotFoundError):
                    directory.rmdir()
            self.mcp_dir = None


class QuotaProbe:
    """A Harness container for ``agy usage --json`` alone, on an internal network of its own
    with the Harness egress proxy, reading with the run environment's credential store (the
    only copy of the login). ``close`` removes the containers and the network."""

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        run_id: str,
        run_dir: Path,
        harness_image: str,
        infra_image: str,
        credentials: CredentialStore,
    ) -> None:
        self.config = config
        self.run_dir = run_dir
        self._harness_image = harness_image
        self._infra_image = infra_image
        self._credentials = credentials
        p = config.prefix
        self.network = f"{p}-q-{run_id}"
        self.names = {role: f"{p}-{role}-{run_id}" for role in ("qagy", "qproxy")}
        self._hosts: dict[str, str] = {}

    @property
    def home(self) -> Path:
        return self.run_dir / "home"

    @property
    def launcher_home(self) -> Path:
        return self.run_dir / "launcher"

    @property
    def log_dir(self) -> Path:
        return self.run_dir / "out"

    def start(self, helper: Helper) -> None:
        for path in (self.home, self.launcher_home, self.log_dir):
            path.mkdir(parents=True, exist_ok=True)
        helper.own(self.run_dir, ["home"])
        helper.make_dirs(
            self.home,
            [str(Path(settings.CREDENTIAL_FILE).parent), str(Path(settings.SCOPE_FILE).parent)],
        )
        self._credentials.ensure_volume()
        self.config.docker(
            "network", "create", "--internal", "--label", f"{MANAGED_LABEL}=true", self.network
        )
        self._hosts[PROXY_ALIAS] = start_proxy(
            self.config,
            self._infra_image,
            self.names["qproxy"],
            self.network,
            self.config.harness_egress,
        )

    def agy_command(self) -> tuple[str, ...]:
        # An empty store is mounted as no login at all, so agy itself reports it the way it
        # does on a host without one (the sign-in message ``read_quota`` recognizes).
        login = self._credentials.volume if self._credentials.fingerprint() else None
        args = harness_args(
            self.config,
            name=self.names["qagy"],
            network=self.network,
            image=self._harness_image,
            home=self.home,
            credentials=login,
            hosts=self._hosts,
        )
        return launcher(
            self.config.docker, args, self.run_dir / "launch.json", self.log_dir, self.run_dir
        )

    def close(self) -> None:
        self.config.docker.remove_containers(self.names.values())
        self.config.docker.remove_networks([self.network])


def _holds(context: Path, digest: str | None) -> bool:
    """Whether an image definition can still be read and has the recorded content."""
    try:
        return images.content_digest(context) == digest
    except OSError:
        return False


class DockerBackend:
    """Run environments on a Docker daemon, plus the stores and caches they share.

    ``extra_tools`` are offered on every run's MCP server next to ``exec_command``;
    ``run_tools`` builds further tools for one run from its ``RunSpec`` (for example the
    issue-index queries, bound to the run's ``RunContext.as_of``). ``retained_images``
    lists image tags pruning keeps besides the current definitions' (the candidate Exec
    images unfinished Replay jobs still need).
    """

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        extra_tools: Sequence[McpTool] = (),
        run_tools: Callable[[RunSpec], Sequence[McpTool]] = lambda spec: (),
        retained_images: Callable[[], Iterable[str]] = lambda: (),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.config = config
        self.layout = StateLayout(config.state_dir)
        self._docker = config.docker
        self._extra_tools = extra_tools
        self._run_tools = run_tools
        self._retained_images = retained_images
        self._clock = clock
        self._harness_image: str | None = None
        self._infra_image: str | None = None
        if config.shared_group:
            # Everything this process creates in the run area must stay usable by the
            # daemon's user, which reaches it through the group only.
            os.umask(0o007)

    @property
    def harness_image(self) -> str:
        if self._harness_image is None:
            definition = images.harness_definition(self.config.prefix)
            self._harness_image = images.ensure(self._docker, definition)
        return self._harness_image

    @property
    def helper(self) -> Helper:
        return Helper(self._docker, self.harness_image, shared_group=self.config.shared_group)

    @property
    def credentials(self) -> CredentialStore:
        return CredentialStore(
            self.layout, self._docker, self.helper, f"{self.config.prefix}-credentials"
        )

    @property
    def sessions_volume(self) -> str:
        return f"{self.config.prefix}-sessions"

    def caches(self) -> CacheStore:
        return CacheStore(self.layout.caches, self.config.cache_max_bytes, self.remove)

    def pruner(self) -> ImagePruner:
        """Prunes this instance's images only: those labelled with its prefix."""
        return ImagePruner(
            self._docker,
            f"{images.PREFIX_LABEL}={self.config.prefix}",
            self.layout.image_prune_stamp,
            self.config.image_prune_interval,
            self._clock,
        )

    def current_images(self) -> set[str]:
        """Tags pruning keeps: the current Harness, infra and ``profiles_dir`` Exec
        definitions', and ``retained_images``."""
        prefix = self.config.prefix
        definitions = [
            images.harness_definition(prefix),
            images.infra_definition(prefix),
            *images.exec_definitions(self.config.profiles_dir, prefix),
        ]
        return {d.tag for d in definitions} | set(self._retained_images())

    @property
    def infra_image(self) -> str:
        if self._infra_image is None:
            definition = images.infra_definition(self.config.prefix)
            self._infra_image = images.ensure(self._docker, definition)
        return self._infra_image

    def _exec_image(self, profile: ProjectProfile, source: ExecImages | None = None) -> ExecImage:
        """The profile's Exec image, built when it has a definition: from the service's
        ``profiles_dir``, or for a candidate (``source``) from a private copy of its
        definition that has the content recorded for it, so a definition changed after the
        job was queued is never built (``DefinitionChanged``)."""
        prefix = self.config.prefix
        if source is None:
            exec_image = images.exec_image(profile.exec_image, self.config.profiles_dir, prefix)
            if exec_image.definition is not None:
                images.ensure(self._docker, exec_image.definition)
            return exec_image
        exec_image = images.exec_image(profile.exec_image, source.profiles_dir, prefix)
        if exec_image.definition is None and source.digest is None:
            return exec_image
        changed = images.DefinitionChanged(
            f"the Exec image definition {profile.exec_image!r} under {source.profiles_dir} is"
            " not the one recorded when the job was queued"
        )
        with tempfile.TemporaryDirectory(prefix=f"{prefix}-exec-") as scratch:
            copy = Path(scratch) / "context"
            if exec_image.definition is not None:
                try:
                    shutil.copytree(exec_image.definition.context, copy)
                except OSError as exc:
                    # Removed or made unreadable since it was looked up, or the copy's own
                    # failure (a full scratch disk) while the definition is as recorded.
                    if not _holds(exec_image.definition.context, source.digest):
                        raise changed from exc
                    raise
            if not copy.is_dir() or images.content_digest(copy) != source.digest:
                raise changed
            definition = images.ImageDefinition(prefix, f"exec-{profile.exec_image}", copy)
            tag = images.ensure(self._docker, definition)
            egress = images.read_egress(copy / images.EGRESS_FILE)
        return ExecImage(tag, egress, exec_image.definition)

    @staticmethod
    def _cache_name(profile: ProjectProfile) -> str:
        return profile.exec_image.replace("/", "_").replace(":", "_")

    def open(self, spec: RunSpec) -> RunEnvironment:
        harness = self.harness_image
        infra = self.infra_image
        exec_image = self._exec_image(spec.profile, spec.ctx.exec_images)
        self.pruner().maybe_prune(self.current_images())
        cache_name = self._cache_name(spec.profile)
        caches = self.caches()
        cache_dir = caches.acquire(cache_name)
        caches.enforce(in_use={cache_name})
        credentials = self.credentials
        credentials.ensure_volume()
        self._docker.ensure_bind_volume(self.sessions_volume, self.layout.sessions)
        environment = RunEnvironment(
            self.config,
            run_id=spec.run_id,
            run_dir=spec.run_dir,
            record_dir=spec.record_dir,
            harness_image=harness,
            infra_image=infra,
            exec_image=exec_image,
            cache_dir=cache_dir,
            credentials=credentials,
            sessions_volume=self.sessions_volume,
            session_dir=session_key(spec.ctx.mode.value, spec.ctx.repo, spec.issue_number),
            web_search=spec.web_search,
            extra_tools=[*self._extra_tools, *self._run_tools(spec)],
        )
        try:
            environment.start(self.helper)
        except BaseException:
            environment.close()
            raise
        return environment

    def open_exec(self, spec: RerunSpec) -> ExecSandbox:
        """A fresh Exec container around an existing worktree, with no Harness: for the
        Replay re-run of the commands a Reproduction claims."""
        infra = self.infra_image
        exec_image = self._exec_image(spec.profile, spec.exec_images)
        cache_dir = self.caches().acquire(self._cache_name(spec.profile))
        helper = self.helper
        pin_customization_dirs(spec.worktree)
        helper.own(spec.worktree.parent, [spec.worktree.name])
        helper.own(cache_dir.parent, [cache_dir.name])
        sandbox = ExecSandbox(
            self.config,
            run_id=spec.run_id,
            worktree=spec.worktree,
            infra_image=infra,
            exec_image=exec_image,
            cache_dir=cache_dir,
        )
        try:
            sandbox.start()
        except BaseException:
            sandbox.close()
            raise
        return sandbox

    def remove(self, path: Path) -> None:
        self.helper.remove(path)

    def read_quota(self) -> QuotaReading:
        """``QuotaReader``: ``agy usage --json`` in a Harness container on the credential
        store, so the login exists only there. agy's answer is read exactly as on the host
        (``AgyHarness.read_quota``); when the container cannot be started the reading fails
        as ``runtime_error``."""
        run_id = f"q{time.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}"
        run_dir = self.layout.runs / run_id
        probe: QuotaProbe | None = None
        try:
            run_dir.mkdir(parents=True)
            probe = QuotaProbe(
                self.config,
                run_id=run_id,
                run_dir=run_dir,
                harness_image=self.harness_image,
                infra_image=self.infra_image,
                credentials=self.credentials,
            )
            probe.start(self.helper)
            harness = AgyHarness(
                home=probe.launcher_home, log_dir=probe.log_dir, agy_command=probe.agy_command()
            )
            return harness.read_quota()
        except (DockerError, OSError, subprocess.SubprocessError) as exc:
            log.warning("quota reading could not start: %s: %s", type(exc).__name__, exc)
            return QuotaReading((), ErrorKind.RUNTIME_ERROR)
        finally:
            if probe is not None:
                probe.close()
            with contextlib.suppress(DockerError, OSError, subprocess.SubprocessError):
                self.remove(run_dir)
