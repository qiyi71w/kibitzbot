"""The verdicts of the host isolation check (``deploy/n1-check.py``) on the Exec container.

A fake backend answers each probe command the way an Exec container would in a given
situation, so these tests pin what the script concludes from it: a check passes only on
positive evidence, never because a probe failed to run.
"""

from __future__ import annotations

import importlib.util
import os
import pwd
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kibitzbot.runtime.environment import CACHE_MOUNT
from kibitzbot.runtime.execution import Captured
from kibitzbot.runtime.settings import WORKDIR, WORKSPACE_CUSTOMIZATION_DIRS

SCRIPT = Path(__file__).parent.parent / "deploy" / "n1-check.py"


def load_script():
    spec = importlib.util.spec_from_file_location("n1_check", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    spec.loader.exec_module(module)
    return module


n1 = load_script()

PINNED = [f"{WORKDIR}/{d}" for d in WORKSPACE_CUSTOMIZATION_DIRS]
STANDARD_MOUNTS = [
    ("/", "overlay"),
    ("/proc", "proc"),
    ("/dev", "tmpfs"),
    ("/dev/pts", "devpts"),
    ("/sys", "sysfs"),
    ("/sys/fs/cgroup", "cgroup2"),
    ("/dev/mqueue", "mqueue"),
    ("/dev/shm", "tmpfs"),  # noqa: S108 - mount points inside the container
    ("/tmp", "tmpfs"),  # noqa: S108
    ("/etc/resolv.conf", "ext4"),
    ("/etc/hostname", "ext4"),
    ("/etc/hosts", "ext4"),
    ("/proc/sys", "proc"),
    ("/proc/kcore", "tmpfs"),
    ("/sys/firmware", "tmpfs"),
    (WORKDIR, "ext4"),
    *((p, "tmpfs") for p in PINNED),
    (CACHE_MOUNT, "ext4"),
]
GVISOR_MOUNTS = [
    ("/", "overlay"),
    ("/dev", "dev"),
    ("/dev/pts", "devpts"),
    ("/dev/shm", "tmpfs"),  # noqa: S108
    ("/proc", "proc"),
    ("/sys", "sysfs"),
    ("/sys/fs/cgroup", "tmpfs"),
    *((f"/sys/fs/cgroup/{c}", "cgroup") for c in ("cpu", "cpuacct", "cpuset", "memory", "pids")),
    ("/tmp", "tmpfs"),  # noqa: S108
    ("/etc/resolv.conf", "ext4"),
    ("/etc/hostname", "ext4"),
    ("/etc/hosts", "ext4"),
    (WORKDIR, "ext4"),
    *((p, "tmpfs") for p in PINNED),
    (CACHE_MOUNT, "ext4"),
]


class FakeHost:
    """The run user's slice and rootless Docker daemon as the host shows them."""

    def __init__(self, root: Path) -> None:
        uid = os.getuid()
        self.run_host = n1.RunHost(
            pwd.getpwuid(uid).pw_name, cgroup=root / "cgroup", proc=root / "proc"
        )
        self.slice = root / "cgroup" / "user.slice" / f"user-{uid}.slice"
        self.service = self.slice / f"user@{uid}.service" / "app.slice" / "docker.service"
        self.service.mkdir(parents=True)
        self.oom_kill = 4
        self._events()
        self._process(100, "rootlesskit", 5000)
        self._process(120, "dockerd", 5100)
        (self.service / "cgroup.procs").write_text("100\n120\n")

    def _events(self) -> None:
        (self.slice / "memory.events").write_text(
            f"low 0\nhigh 0\nmax 7218\noom {self.oom_kill}\noom_kill {self.oom_kill}\n"
        )

    def _process(self, pid: int, comm: str, start: int) -> None:
        proc = self.run_host.proc / str(pid)
        proc.mkdir(parents=True)
        (proc / "comm").write_text(f"{comm}\n")
        fields = ["S", "1", *(["0"] * 17), str(start), "0", "0"]
        (proc / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}\n")

    def oom_kills(self, n: int) -> None:
        self.oom_kill += n
        self._events()

    def restart_dockerd(self) -> None:
        self._process(140, "dockerd", 9100)
        (self.service / "cgroup.procs").write_text("100\n140\n")


def ok(exit_code: int | None = 0, stdout: str = "", stderr: str = "") -> Captured:
    return Captured(exit_code, exit_code is None, stdout, stderr, 1.0)


class FakeSandbox:
    def __init__(self, container: dict, answers: dict, host: FakeHost) -> None:
        self.container = container
        self.answers = answers
        self.host = host
        self.names = {"exec": "exec-1", "xproxy": "xproxy-1"}

    def run(self, command: str, cwd: str) -> Captured:
        if "/dev/zero" in command:
            self.host.oom_kills(self.answers.get("oom kills", 1))
            if self.answers.get("dockerd restarts"):
                self.host.restart_dockerd()
            if self.answers.get("hog kills the container"):
                self.container["running"] = False
            return self.answers["hog"]
        if "mountinfo" in command:
            return self.answers["mounts"]
        if "antigravity-oauth-token" in command:
            return self.answers["scan"]
        if "hooks.json" in command:
            return ok(stdout="\n".join(f"{d}:0" for d in WORKSPACE_CUSTOMIZATION_DIRS))
        if command == "echo alive":
            return ok(stdout="alive\n")
        return ok()

    def close(self) -> None:
        pass


class FakeBackend:
    def __init__(self, root: Path, answers: dict, host: FakeHost) -> None:
        self.layout = SimpleNamespace(root=root, runs=root)
        self.answers = answers
        self.host = host
        self.containers: dict[str, dict] = {}
        self.config = SimpleNamespace(docker=self.docker)

    def open_exec(self, spec) -> FakeSandbox:
        container = {"running": True}
        self.containers["exec-1"] = container
        return FakeSandbox(container, self.answers, self.host)

    def docker(self, *args: str, check: bool = True, **_: object):
        assert args[:3] == ("inspect", "--format", "{{.State.Running}}")
        running = self.containers[args[3]]["running"]
        return subprocess.CompletedProcess(args, 0, b"true\n" if running else b"false\n", b"")

    def remove(self, path: Path) -> None:
        pass


def results(tmp_path: Path, host: FakeHost | None = None, **answers: object) -> dict[str, dict]:
    defaults: dict[str, object] = {
        "hog": ok(128),
        "mounts": ok(stdout="".join(f"{p} {t}\n" for p, t in STANDARD_MOUNTS)),
        "scan": ok(),
    }
    host = host or FakeHost(tmp_path / "host")
    backend = FakeBackend(tmp_path / "runs", {**defaults, **answers}, host)
    found = n1.exec_checks(backend, "image", [], [], memory=host.run_host)
    return {r["check"]: r for r in found if r["check"] != "exec-direct-denied"}


def verdicts(tmp_path: Path, **answers: object) -> dict[str, bool]:
    return {name: r["ok"] for name, r in results(tmp_path, **answers).items()}


def test_a_clean_exec_container_passes_every_check(tmp_path):
    got = verdicts(tmp_path)
    assert got["exec-no-credential"]
    assert got["exec-mounts-only-worktree-and-cache"]
    assert got["exec-memory-killed"]
    assert got["exec-starts-after-oom"]


@pytest.mark.parametrize(
    ("hog", "kills_container"),
    [
        pytest.param(ok(128), False, id="exec lost, container still up"),
        pytest.param(ok(137), False, id="the hog gets SIGKILL in the container"),
        pytest.param(ok(128), True, id="the gVisor sandbox is killed with the hog"),
    ],
)
def test_a_memory_kill_passes(tmp_path, hog, kills_container):
    got = verdicts(tmp_path, hog=hog, **{"hog kills the container": kills_container})
    assert got["exec-memory-killed"]


def test_the_memory_check_reports_what_it_concluded_from(tmp_path):
    got = results(tmp_path)["exec-memory-killed"]
    assert got["ok"]
    assert (got["host_before"]["oom_kill"], got["host_after"]["oom_kill"]) == (4, 5)
    assert got["host_before"]["dockerd"] == got["host_after"]["dockerd"]


@pytest.mark.parametrize(
    "hog",
    [
        pytest.param(ok(128), id="exec lost"),
        pytest.param(ok(137), id="SIGKILL"),
        pytest.param(ok(127, stderr="bash: line 1: head: command not found"), id="no command"),
        pytest.param(ok(1, stderr="tail: write error"), id="ordinary failure"),
        pytest.param(ok(126, stderr="OCI runtime exec failed"), id="exec did not start"),
    ],
)
def test_no_memory_kill_is_concluded_without_a_kernel_oom_kill(tmp_path, hog):
    assert not verdicts(tmp_path, hog=hog, **{"oom kills": 0})["exec-memory-killed"]


@pytest.mark.parametrize(
    "hog",
    [pytest.param(ok(None), id="timeout"), pytest.param(ok(0, stdout="survived\n"), id="survived")],
)
def test_a_hog_that_was_not_stopped_is_no_memory_kill(tmp_path, hog):
    assert not verdicts(tmp_path, hog=hog)["exec-memory-killed"]


def test_a_restarted_docker_daemon_fails_the_memory_check(tmp_path):
    assert not verdicts(tmp_path, **{"dockerd restarts": True})["exec-memory-killed"]


@pytest.mark.parametrize(
    "break_host",
    [
        pytest.param(lambda h: (h.slice / "memory.events").unlink(), id="no memory.events"),
        pytest.param(lambda h: (h.slice / "memory.events").write_text("oom 1\n"), id="no count"),
        pytest.param(lambda h: (h.service / "cgroup.procs").unlink(), id="no docker.service"),
        pytest.param(lambda h: (h.service / "cgroup.procs").write_text("100\n"), id="no dockerd"),
        pytest.param(
            lambda h: setattr(h, "run_host", n1.RunHost("no-such-user-n1")), id="no run user"
        ),
    ],
)
def test_unreadable_host_evidence_fails_the_memory_check_with_a_reason(tmp_path, break_host):
    host = FakeHost(tmp_path / "host")
    break_host(host)
    got = results(tmp_path, host=host)["exec-memory-killed"]
    assert not got["ok"]
    assert got["host_before"]["error"]


def test_a_found_credential_fails(tmp_path):
    got = verdicts(tmp_path, scan=ok(stdout="/srv/state/credentials/antigravity-oauth-token\n"))
    assert not got["exec-no-credential"]


@pytest.mark.parametrize(
    "scan",
    [
        pytest.param(ok(127, stderr="bash: line 1: du: command not found"), id="no scan tool"),
        pytest.param(ok(1, stderr="du: fts_read failed: /: Input/output error"), id="scan error"),
        pytest.param(ok(None), id="timeout"),
    ],
)
def test_an_incomplete_credential_scan_fails(tmp_path, scan):
    assert not verdicts(tmp_path, scan=scan)["exec-no-credential"]


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param(("/data", "ext4"), id="data volume"),
        pytest.param(("/mnt/state", "ext4"), id="state elsewhere"),
        pytest.param(("/opt/cache", "tmpfs"), id="a second tmpfs"),
        pytest.param((f"{WORKDIR}/extra", "ext4"), id="under the worktree"),
        pytest.param(("/dev/disk", "ext4"), id="a disk under /dev"),
        pytest.param(("/dev/data", "overlay"), id="an overlay under /dev"),
        pytest.param(("/opt/dev", "dev"), id="a dev filesystem elsewhere"),
    ],
)
def test_an_extra_mount_fails(tmp_path, extra):
    mounts = [*STANDARD_MOUNTS, extra]
    got = verdicts(tmp_path, mounts=ok(stdout="".join(f"{p} {t}\n" for p, t in mounts)))
    assert not got["exec-mounts-only-worktree-and-cache"]


def test_a_missing_expected_mount_fails(tmp_path):
    mounts = [m for m in STANDARD_MOUNTS if m[0] != CACHE_MOUNT]
    got = verdicts(tmp_path, mounts=ok(stdout="".join(f"{p} {t}\n" for p, t in mounts)))
    assert not got["exec-mounts-only-worktree-and-cache"]


@pytest.mark.parametrize(
    "mounts", [pytest.param(STANDARD_MOUNTS, id="runc"), pytest.param(GVISOR_MOUNTS, id="gVisor")]
)
def test_the_runtime_mounts_pass(tmp_path, mounts):
    got = verdicts(tmp_path, mounts=ok(stdout="".join(f"{p} {t}\n" for p, t in mounts)))
    assert got["exec-mounts-only-worktree-and-cache"]


def _scan(root: Path, path_dirs: list[Path]) -> Captured:
    """Run the scan command with local bash on ``root`` instead of ``/``."""
    command = n1.credential_scan(root=str(root), paths=[root / "state"])
    proc = subprocess.run(
        ["/bin/bash", "-c", command],
        capture_output=True,
        text=True,
        env={"PATH": ":".join(map(str, path_dirs))},
        timeout=30,
        check=False,
    )
    return Captured(proc.returncode, False, proc.stdout, proc.stderr, 0.1)


@pytest.mark.skipif(sys.platform != "linux", reason="coreutils du")
def test_the_scan_command_finds_credentials_and_reports_a_missing_tool(tmp_path):
    root = tmp_path / "root"
    (root / "home" / "x").mkdir(parents=True)
    (root / "home" / "x" / "notes").write_text("n")
    system = [Path("/usr/bin"), Path("/bin")]

    clean = _scan(root, system)
    assert clean.exit_code == 0
    assert clean.stdout == ""
    assert n1.credential_scan_complete(clean)

    (root / "home" / "x" / "credential-user-scope").write_text("s")
    (root / "state").mkdir()
    found = _scan(root, system)
    assert sorted(found.stdout.split()) == sorted(
        [str(root / "home" / "x" / "credential-user-scope"), str(root / "state")]
    )

    bare = tmp_path / "bin"
    bare.mkdir()
    no_du = _scan(root, [bare])
    assert no_du.stdout == ""
    assert not n1.credential_scan_complete(no_du)
