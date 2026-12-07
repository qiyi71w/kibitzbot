"""The verdicts of the host isolation check (``deploy/n1-check.py``) on the Exec container.

A fake backend answers each probe command the way an Exec container would in a given
situation, so these tests pin what the script concludes from it: a check passes only on
positive evidence, never because a probe failed to run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pwd
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kibitzbot.runtime.docker import DockerError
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
    """The run user's slice and rootless Docker daemons as the host shows them."""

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
        self.pids = {"rootlesskit": 100, "dockerd": 120, "containerd": 130}
        for name, pid in self.pids.items():
            self._process(pid, name, 5000 + pid)
        self._procs()

    def _procs(self) -> None:
        (self.service / "cgroup.procs").write_text("".join(f"{p}\n" for p in self.pids.values()))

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

    def restart(self, daemon: str) -> None:
        """The same pid again with a later start time: the case only the start time tells."""
        pid = self.pids[daemon]
        (self.run_host.proc / str(pid) / "stat").unlink()
        (self.run_host.proc / str(pid) / "comm").unlink()
        self.run_host.proc.joinpath(str(pid)).rmdir()
        self._process(pid, daemon, 9000 + pid)

    def stop(self, daemon: str) -> None:
        del self.pids[daemon]
        self._procs()


def ok(exit_code: int | None = 0, stdout: str = "", stderr: str = "") -> Captured:
    return Captured(exit_code, exit_code is None, stdout, stderr, 1.0)


ANSWERS: dict[str, object] = {
    "hog": ok(128),
    "mounts": ok(stdout="".join(f"{p} {t}\n" for p, t in STANDARD_MOUNTS)),
    "scan": ok(),
}


class FakeSandbox:
    def __init__(self, container: dict, backend: FakeBackend) -> None:
        self.container = container
        self.backend = backend
        self.answers = backend.answers
        self.host = backend.host
        self.names = {"exec": "exec-1", "xproxy": "xproxy-1"}

    def run(self, command: str, cwd: str) -> Captured:
        if "/dev/zero" in command:
            self.host.oom_kills(self.answers.get("oom kills", 1))
            if "restarts" in self.answers:
                self.host.restart(self.answers["restarts"])
            if "dies" in self.answers:
                self.host.stop(self.answers["dies"])
            if self.answers.get("hog kills the container"):
                self.container["running"] = False
            if self.answers.get("no new container"):
                self.backend.broken = True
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
        self.broken = False
        """No container starts on the daemon any more."""
        self.config = SimpleNamespace(docker=self.docker)

    def open_exec(self, spec) -> FakeSandbox:
        if self.broken:
            raise DockerError(f"container kibitz-exec-{spec.run_id} did not start")
        container = {"running": True}
        self.containers["exec-1"] = container
        return FakeSandbox(container, self)

    def docker(self, *args: str, check: bool = True, **_: object):
        if args[0] == "ps":
            if self.answers.get("docker ps hangs"):
                raise subprocess.TimeoutExpired(["docker", *args], 600)
            if self.answers.get("docker ps fails"):
                return subprocess.CompletedProcess(args, 1, b"", b"Cannot connect to the daemon")
            names = ["exec-1", "xproxy-1", *self.answers.get("other containers", [])]
            return subprocess.CompletedProcess(args, 0, "".join(f"{n}\n" for n in names).encode())
        assert args[:3] == ("inspect", "--format", "{{.State.Running}}")
        running = self.containers[args[3]]["running"]
        return subprocess.CompletedProcess(args, 0, b"true\n" if running else b"false\n", b"")

    def remove(self, path: Path) -> None:
        if self.broken:  # the helper container that deletes it cannot start either
            raise DockerError("docker run failed (125): cannot start the helper")


def results(tmp_path: Path, host: FakeHost | None = None, **answers: object) -> dict[str, dict]:
    host = host or FakeHost(tmp_path / "host")
    backend = FakeBackend(tmp_path / "runs", {**ANSWERS, **answers}, host)
    found: list[dict] = []
    n1.exec_checks(found, backend, "image", [], [], memory=host.run_host)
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
    assert set(got["host_before"]["daemons"]) == {"rootlesskit", "dockerd", "containerd"}
    assert got["host_before"]["daemons"] == got["host_after"]["daemons"]
    assert got["daemons_changed"] == []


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


@pytest.mark.parametrize("daemon", n1.DAEMONS)
def test_a_restarted_docker_daemon_fails_the_memory_check(tmp_path, daemon):
    got = results(tmp_path, restarts=daemon)["exec-memory-killed"]
    assert not got["ok"]
    assert got["daemons_changed"] == [daemon]


@pytest.mark.parametrize("daemon", n1.DAEMONS)
def test_a_docker_daemon_gone_after_the_hog_fails_the_memory_check(tmp_path, daemon):
    got = results(tmp_path, dies=daemon)["exec-memory-killed"]
    assert not got["ok"]
    assert f"0 {daemon} processes" in got["host_after"]["error"]


@pytest.mark.parametrize(
    "break_host",
    [
        pytest.param(lambda h: (h.slice / "memory.events").unlink(), id="no memory.events"),
        pytest.param(lambda h: (h.slice / "memory.events").write_text("oom 1\n"), id="no count"),
        pytest.param(lambda h: (h.service / "cgroup.procs").unlink(), id="no docker.service"),
        *(pytest.param(lambda h, d=d: h.stop(d), id=f"no {d}") for d in n1.DAEMONS),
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


@pytest.mark.parametrize(
    ("answers", "found"),
    [
        pytest.param(
            {"other containers": ["kibitz-exec-r1", "kibitz-agy-r1"]},
            {"other_containers": ["kibitz-agy-r1", "kibitz-exec-r1"]},
            id="a run's containers",
        ),
        pytest.param(
            {"docker ps fails": True},
            {"error": "docker ps failed (1): Cannot connect to the daemon"},
            id="no container list",
        ),
    ],
)
def test_other_containers_on_the_daemon_fail_the_memory_check_without_the_hog(
    tmp_path, answers, found
):
    host = FakeHost(tmp_path / "host")
    got = results(tmp_path, host=host, **answers)
    assert not got["exec-memory-killed"]["ok"]
    assert found.items() <= got["exec-memory-killed"].items()
    assert host.oom_kill == 4  # the hog never ran
    assert "exec-starts-after-oom" not in got


@pytest.mark.parametrize("value", [None, ""])
def test_an_unset_or_empty_run_user_is_the_default(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("KIBITZ_RUN_USER", raising=False)
    else:
        monkeypatch.setenv("KIBITZ_RUN_USER", value)
    assert n1.run_user() == "kibitz-run"


def run_main(tmp_path, monkeypatch, capsys, harness, **answers) -> tuple[int, list[dict], FakeHost]:
    host = FakeHost(tmp_path / "host")
    backend = FakeBackend(tmp_path / "runs", {**ANSWERS, **answers}, host)
    monkeypatch.setattr(n1, "load_config", lambda path: None)
    monkeypatch.setattr(n1, "runtime_config", lambda config: None)
    monkeypatch.setattr(n1, "DockerBackend", lambda config: backend)
    monkeypatch.setattr(n1, "RunHost", lambda user: host.run_host)
    monkeypatch.setattr(n1, "harness_checks", harness)
    code = n1.main(["--exec-image", "image", "--memory"])
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()], host


def no_harness(*_: object) -> None:
    raise DockerError("docker network failed (1): Cannot connect to the daemon")


def test_no_new_container_after_the_hog_fails_with_the_reason_and_a_summary(
    tmp_path, monkeypatch, capsys
):
    code, lines, _ = run_main(
        tmp_path, monkeypatch, capsys, no_harness, **{"no new container": True}
    )
    checks = {line.get("check"): line for line in lines}
    assert code == 1
    assert not checks["exec-starts-after-oom"]["ok"]
    assert "did not start" in checks["exec-starts-after-oom"]["error"]
    assert not checks["harness-aborted"]["ok"]
    assert "Cannot connect" in checks["harness-aborted"]["error"]
    failed = sum(not line["ok"] for line in lines[:-1])
    assert lines[-1] == {"summary": {"checks": len(lines) - 1, "failed": failed}}


def test_a_hanging_container_list_fails_the_memory_check_and_still_summarizes(
    tmp_path, monkeypatch, capsys
):
    code, lines, host = run_main(
        tmp_path, monkeypatch, capsys, lambda *_: None, **{"docker ps hangs": True}
    )
    checks = {line.get("check"): line for line in lines}
    assert code == 1
    assert "timed out" in checks["exec-memory-killed"]["error"]
    assert host.oom_kill == 4  # the hog never ran
    assert lines[-1] == {"summary": {"checks": len(lines) - 1, "failed": 1}}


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
