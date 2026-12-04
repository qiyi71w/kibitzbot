"""The verdicts of the host isolation check (``deploy/n1-check.py``) on the Exec container.

A fake backend answers each probe command the way an Exec container would in a given
situation, so these tests pin what the script concludes from it: a check passes only on
positive evidence, never because a probe failed to run.
"""

from __future__ import annotations

import importlib.util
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


def ok(exit_code: int | None = 0, stdout: str = "", stderr: str = "") -> Captured:
    return Captured(exit_code, exit_code is None, stdout, stderr, 1.0)


class FakeSandbox:
    def __init__(self, container: dict, answers: dict[str, Captured]) -> None:
        self.container = container
        self.answers = answers
        self.names = {"exec": "exec-1", "xproxy": "xproxy-1"}

    def run(self, command: str, cwd: str) -> Captured:
        if "/dev/zero" in command:
            answer = self.answers["hog"]
            if self.answers.get("hog kills the container"):
                self.container["running"] = False
            self.container["inspect"] = self.answers.get("inspect after the hog", "ok")
            return answer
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
    def __init__(self, root: Path, answers: dict[str, Captured]) -> None:
        self.layout = SimpleNamespace(root=root, runs=root)
        self.answers = answers
        self.containers: dict[str, dict] = {}
        self.config = SimpleNamespace(docker=self.docker)

    def open_exec(self, spec) -> FakeSandbox:
        container = {"running": True, "inspect": self.answers.get("inspect before the hog", "ok")}
        self.containers["exec-1"] = container
        return FakeSandbox(container, self.answers)

    def docker(self, *args: str, check: bool = True, **_: object):
        assert args[:3] == ("inspect", "--format", "{{.State.Running}}")
        container = self.containers[args[3]]
        if container["inspect"] == "fails":
            return subprocess.CompletedProcess(args, 1, b"", b"Cannot connect to the daemon")
        if container["inspect"] == "unknown":
            return subprocess.CompletedProcess(args, 0, b"\n", b"")
        running = container["running"]
        return subprocess.CompletedProcess(args, 0, b"true\n" if running else b"false\n", b"")

    def remove(self, path: Path) -> None:
        pass


def verdicts(tmp_path: Path, **answers: Captured | bool) -> dict[str, bool]:
    defaults: dict[str, Captured | bool] = {
        "hog": ok(137),
        "mounts": ok(stdout="".join(f"{p} {t}\n" for p, t in STANDARD_MOUNTS)),
        "scan": ok(),
    }
    backend = FakeBackend(tmp_path, {**defaults, **answers})
    results = n1.exec_checks(backend, "image", [], [], memory=True)
    return {r["check"]: r["ok"] for r in results if r["check"] != "exec-direct-denied"}


def test_a_clean_exec_container_passes_every_check(tmp_path):
    got = verdicts(tmp_path)
    assert got["exec-no-credential"]
    assert got["exec-mounts-only-worktree-and-cache"]
    assert got["exec-memory-killed"]
    assert got["exec-starts-after-oom"]


@pytest.mark.parametrize(
    ("hog", "kills_container"),
    [
        pytest.param(ok(137), False, id="the hog gets SIGKILL in the container"),
        pytest.param(ok(128), True, id="the gVisor sandbox is killed with the hog"),
        pytest.param(ok(137), True, id="the container is killed with SIGKILL"),
    ],
)
def test_a_memory_kill_passes(tmp_path, hog, kills_container):
    got = verdicts(tmp_path, hog=hog, **{"hog kills the container": kills_container})
    assert got["exec-memory-killed"]


@pytest.mark.parametrize(
    "hog",
    [
        pytest.param(ok(None), id="timeout"),
        pytest.param(ok(127, stderr="bash: line 1: head: command not found"), id="no command"),
        pytest.param(ok(1, stderr="tail: write error"), id="ordinary failure"),
        pytest.param(ok(126, stderr="OCI runtime exec failed"), id="exec did not start"),
        pytest.param(ok(0, stdout="survived\n"), id="survived"),
    ],
)
def test_no_memory_kill_is_concluded_without_one(tmp_path, hog):
    assert not verdicts(tmp_path, hog=hog)["exec-memory-killed"]


def test_a_failed_probe_that_left_the_container_down_is_no_memory_kill(tmp_path):
    got = verdicts(tmp_path, hog=ok(None), **{"hog kills the container": True})
    assert not got["exec-memory-killed"]


@pytest.mark.parametrize("inspect", ["fails", "unknown"])
@pytest.mark.parametrize(
    ("hog", "kills_container"),
    [
        pytest.param(ok(128), False, id="exec lost, container still up"),
        pytest.param(ok(1, stderr="error"), False, id="ordinary failure"),
        pytest.param(ok(137), False, id="SIGKILL"),
        pytest.param(ok(128), True, id="container gone"),
    ],
)
def test_no_memory_kill_is_concluded_while_the_container_state_is_unknown(
    tmp_path, inspect, hog, kills_container
):
    got = verdicts(
        tmp_path,
        hog=hog,
        **{"hog kills the container": kills_container, "inspect after the hog": inspect},
    )
    assert not got["exec-memory-killed"]


@pytest.mark.parametrize("inspect", ["fails", "unknown"])
def test_no_memory_kill_is_concluded_when_the_container_was_not_seen_running(tmp_path, inspect):
    got = verdicts(tmp_path, **{"inspect before the hog": inspect, "inspect after the hog": "ok"})
    assert not got["exec-memory-killed"]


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
