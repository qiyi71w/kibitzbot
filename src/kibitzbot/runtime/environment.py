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
import secrets
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kibitzbot.harness.agy import DEFAULT_PRINT_TIMEOUTS
from kibitzbot.phases import Phase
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
    from kibitzbot.profile import ProjectProfile
    from kibitzbot.runtime.phase_runner import RerunSpec, RunSpec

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


def hardening() -> list[str]:
    """``docker run`` options every kibitzbot container gets."""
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
    ]


def runtime_args(config: RuntimeConfig) -> list[str]:
    runtime = config.container_runtime
    return ["--runtime", runtime] if runtime else []


def start_proxy(
    config: RuntimeConfig, infra_image: str, name: str, network: str, allow: Sequence[str]
) -> None:
    """An egress proxy on ``network`` (alias ``egress-proxy``) that only reaches ``allow``."""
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
        infra_image,
        "/app/proxy.py",
    )
    docker("network", "connect", "bridge", name)
    wait_log(docker, name, '"event": "start"')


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
        if self._exec_image.egress:
            start_proxy(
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
            *hardening(),
            *self.config.exec_resources.args(),
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev,size=2g",  # noqa: S108 - the container's private tmpfs
            *runtime_args(self.config),
            *env,
            "--mount",
            f"type=bind,src={self.worktree.resolve()},dst={settings.WORKDIR}",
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
        repository_agents: set[str],
        extra_tools: Sequence[McpTool] = (),
    ) -> None:
        self.config = config
        self.run_id = run_id
        self.run_dir = run_dir
        self.record_dir = record_dir
        self.web_search = web_search
        self.agent = settings.agent_name(run_id, repository_agents)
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
        # inner directory is mounted into the relay container.
        self.mcp_dir = Path(tempfile.mkdtemp(prefix="kibitz-mcp-", dir=SOCKET_PARENT))
        socket_dir = self.mcp_dir / "sock"
        socket_dir.mkdir(mode=0o711)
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
        helper.write_files(self.home, files)
        helper.make_dirs(self.home, [str(Path(settings.SCOPE_FILE).parent)])
        helper.own(self.run_dir, ["work", "out", "home"])
        helper.own(self._cache_dir.parent, [self._cache_dir.name])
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
        start_proxy(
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
            *hardening(),
            "--mount",
            f"type=bind,src={socket_dir},dst=/sock",
            "--env",
            "RELAY_SOCKET=/sock/mcp.sock",
            "--env",
            f"RELAY_PORT={RELAY_PORT}",
            self._infra_image,
            "/app/relay.py",
        )
        self.exec.start()
        wait_log(d, self.names["mcp"], "relay ready")

    def agy_command(self) -> tuple[str, ...]:
        """``agy_command`` for ``AgyHarness``: the launcher with this run's spec."""
        spec = self.run_dir / "launch.json"
        spec.write_text(
            json.dumps(
                {
                    "docker": [self._docker.binary, *self._harness_run_args()],
                    "env": self._docker.client_env(),
                    "log_dir": str(self.log_dir),
                    "log_mount": LOG_MOUNT,
                    "tee_dir": str(self.tee_dir),
                }
            )
        )
        return (sys.executable, "-m", "kibitzbot.runtime.launch", str(spec))

    def _harness_run_args(self) -> list[str]:
        home = settings.CONTAINER_HOME
        proxy = f"http://{PROXY_ALIAS}:{PROXY_PORT}"
        no_proxy = f"{MCP_ALIAS},localhost,127.0.0.1"
        creds = self._credentials.volume
        sessions = self._sessions_volume
        mounts = [
            f"type=bind,src={self.home.resolve()},dst={home}",
            f"type=bind,src={self.worktree.resolve()},dst={settings.WORKDIR}",
            f"type=bind,src={self.log_dir.resolve()},dst={LOG_MOUNT}",
            f"type=volume,src={creds},dst={home}/{settings.CREDENTIAL_FILE},"
            f"volume-subpath={CREDENTIAL_NAME}",
            f"type=volume,src={creds},dst={home}/{settings.SCOPE_FILE},volume-subpath={SCOPE_NAME}",
            f"type=volume,src={sessions},dst={home}/{settings.CONVERSATIONS_DIR},"
            f"volume-subpath={self._session_dir}/conversations",
            f"type=volume,src={sessions},dst={home}/{settings.BRAIN_DIR},"
            f"volume-subpath={self._session_dir}/brain",
        ]
        args = [
            "run",
            "--rm",
            "--name",
            self.names["agy"],
            "--network",
            self.harness_network,
            *hardening(),
            *self.config.harness_resources.args(),
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=512m",  # noqa: S108 - the container's private tmpfs
            *runtime_args(self.config),
            "--env",
            "AGY_CLI_DISABLE_AUTO_UPDATE=true",
        ]
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            args += ["--env", f"{key}={proxy}"]
        args += ["--env", f"NO_PROXY={no_proxy}", "--env", f"no_proxy={no_proxy}"]
        for mount in mounts:
            args += ["--mount", mount]
        return [*args, self._harness_image]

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


class DockerBackend:
    """Run environments on a Docker daemon, plus the stores and caches they share.

    ``extra_tools`` are offered on every run's MCP server next to ``exec_command``;
    ``run_tools`` builds further tools for one run from its ``RunSpec`` (for example the
    issue-index queries, bound to the run's ``RunContext.as_of``).
    """

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        extra_tools: Sequence[McpTool] = (),
        run_tools: Callable[[RunSpec], Sequence[McpTool]] = lambda spec: (),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.config = config
        self.layout = StateLayout(config.state_dir)
        self._docker = config.docker
        self._extra_tools = extra_tools
        self._run_tools = run_tools
        self._clock = clock
        self._harness_image: str | None = None
        self._infra_image: str | None = None

    @property
    def harness_image(self) -> str:
        if self._harness_image is None:
            definition = images.harness_definition(self.config.prefix)
            self._harness_image = images.ensure(self._docker, definition)
        return self._harness_image

    @property
    def helper(self) -> Helper:
        return Helper(self._docker, self.harness_image)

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
        prefix = self.config.prefix
        definitions = [
            images.harness_definition(prefix),
            images.infra_definition(prefix),
            *images.exec_definitions(self.config.profiles_dir, prefix),
        ]
        return {d.tag for d in definitions}

    @property
    def infra_image(self) -> str:
        if self._infra_image is None:
            definition = images.infra_definition(self.config.prefix)
            self._infra_image = images.ensure(self._docker, definition)
        return self._infra_image

    def _exec_image(self, profile: ProjectProfile) -> ExecImage:
        exec_image = images.exec_image(
            profile.exec_image, self.config.profiles_dir, self.config.prefix
        )
        if exec_image.definition is not None:
            images.ensure(self._docker, exec_image.definition)
        return exec_image

    @staticmethod
    def _cache_name(profile: ProjectProfile) -> str:
        return profile.exec_image.replace("/", "_").replace(":", "_")

    def open(self, spec: RunSpec) -> RunEnvironment:
        harness = self.harness_image
        infra = self.infra_image
        exec_image = self._exec_image(spec.profile)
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
            repository_agents=set(spec.repository_agents),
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
        exec_image = self._exec_image(spec.profile)
        cache_dir = self.caches().acquire(self._cache_name(spec.profile))
        helper = self.helper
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
