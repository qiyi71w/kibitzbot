"""The Docker run environment end to end, with a fake agy in a test Harness image.

Skipped unless ``KIBITZ_DOCKER=1``: needs a Docker daemon and builds two small images
(test Harness image, kibitzbot infra image). No model call, no network beyond the
daemon's base image ``python:3.12-slim``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import secrets
import socket
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kibitzbot.cli import main
from kibitzbot.config import load_config
from kibitzbot.context import RunContext
from kibitzbot.harness.agy import DEFAULT_PRINT_TIMEOUTS
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import NEEDS_INFO, Platform, ProjectProfile, WriteStage
from kibitzbot.runner import SessionRef
from kibitzbot.runtime.docker import Docker
from kibitzbot.runtime.environment import DockerBackend, RunEnvironment, RuntimeConfig, session_key
from kibitzbot.runtime.execution import read_records
from kibitzbot.runtime.images import PREFIX_LABEL
from kibitzbot.runtime.phase_runner import ContainerPhaseRunner, RunSpec
from kibitzbot.runtime.worktree import create_worktree
from kibitzbot.service import runtime_config
from kibitzbot.store import Store
from kibitzbot.testing import local_e2e
from kibitzbot.testing.repos import git, make_repo
from kibitzbot.verdict import Primary, ReproductionOutcome

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(os.environ.get("KIBITZ_DOCKER") != "1", reason="set KIBITZ_DOCKER=1"),
]

FAKE_HARNESS = Path(__file__).parent / "fixtures" / "docker" / "fake-harness"
PROFILE = ProjectProfile(
    repo="example/calc",
    exec_image="python:3.12-slim",
    reproduction_platforms=(Platform.LINUX,),
    label_map={**{p.value: None for p in Primary}, NEEDS_INFO: None},
    write_stage=WriteStage.SHADOW,
)
ISSUE = Issue(7, "mean() is wrong", "mean([2, 4]) gives 6.0", "reporter", datetime.now(UTC))


@pytest.fixture(scope="session")
def fake_harness_image() -> Iterator[str]:
    """The test Harness image, referenced by its immutable id: a build in another checkout
    cannot replace it under a run. The tag, unique to this session, only keeps it from
    being a dangling image until the session ends."""
    docker = Docker()
    tag = f"kibitz-test-fake-harness:{secrets.token_hex(6)}"
    docker("build", "--tag", tag, str(FAKE_HARNESS), timeout=900)
    image = docker.text("image", "inspect", "--format", "{{.Id}}", tag)
    yield image
    docker.remove_image(tag)


class FakeHarnessBackend(DockerBackend):
    def __init__(self, config: RuntimeConfig, harness_image: str) -> None:
        super().__init__(config)
        self._harness_image = harness_image
        self.mcp_dirs: list[Path | None] = []
        """Host directory of each opened run's MCP socket."""

    def open(self, spec: RunSpec) -> RunEnvironment:
        environment = super().open(spec)
        self.mcp_dirs.append(environment.mcp_dir)
        return environment


def _remove_instance(backend: DockerBackend) -> None:
    """What a test instance left on the daemon: its volumes and images; none of its
    containers or networks may be left."""
    docker = Docker()
    prefix = backend.config.prefix
    for kind in ("container", "network"):
        names = docker.text(kind, "ls", "-q", "--filter", f"name={prefix}")
        assert names == "", f"{kind}s left behind: {names}"
    docker("volume", "rm", f"{prefix}-credentials", f"{prefix}-sessions", check=False)
    for ref, _ in docker.images(f"{PREFIX_LABEL}={prefix}"):
        docker.remove_image(ref)


@pytest.fixture(params=[False, True], ids=["one-user", "shared-group"])
def backend(
    request: pytest.FixtureRequest, tmp_path: Path, fake_harness_image: str
) -> Iterator[FakeHarnessBackend]:
    """Both layouts: the Orchestrator's own Docker, or the deployment's run area shared
    with the daemon user's group.

    The shared layout needs a rootless daemon, where a container's group 0 is the daemon
    user's group; on a rootful one it is the host's root group. Run it with the state
    under a setgid directory of the daemon user's group, from the Orchestrator's user:
    ``--basetemp=<run area>/test/<dir>`` (the deployment check). ``KIBITZ_DOCKER_RUNTIME``
    sets the containers' OCI runtime (for example ``runsc``)."""
    if request.param:
        security = Docker().text("info", "--format", "{{json .SecurityOptions}}")
        if "rootless" not in security:
            pytest.skip("the shared-group layout needs a rootless Docker daemon")
    prefix = f"kbtest{secrets.token_hex(3)}"
    state = tmp_path / "state"
    umask = os.umask(0o022)
    if request.param:
        # pytest creates its directories 0700; the daemon user reaches the state through
        # them by the group, as it reaches the run area's state directory in a deployment,
        # and removes the state from tmp_path at the end (Helper.remove).
        tmp_path.parent.chmod(tmp_path.parent.stat().st_mode | 0o050)
        tmp_path.chmod(tmp_path.stat().st_mode | 0o070)
        state.mkdir()
        state.chmod(0o2770)
    config = RuntimeConfig(
        state_dir=state,
        profiles_dir=tmp_path,
        prefix=prefix,
        shared_group=request.param,
        container_runtime=os.environ.get("KIBITZ_DOCKER_RUNTIME") or None,
    )
    backend = FakeHarnessBackend(config, fake_harness_image)
    try:
        yield backend
    finally:
        backend.remove(state)
        _remove_instance(backend)
        os.umask(umask)


def _runner(backend: DockerBackend) -> ContainerPhaseRunner:
    return ContainerPhaseRunner(
        backend=backend,
        runs_dir=backend.layout.runs,
        records_dir=backend.layout.records,
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
        run_dir_mode=0o2770 if backend.config.shared_group else 0o700,
    )


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "source"
    return repo, make_repo(repo, {"calc.py": "def mean(v):\n    return sum(v) / (len(v) - 1)\n"})


def test_runs_persist_credential_and_conversation_and_record_commands(
    tmp_path: Path, backend: FakeHarnessBackend, source: tuple[Path, str]
) -> None:
    repo, commit = source
    (tmp_path / "token").write_bytes(b"synthetic-credential\n")
    (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
    backend.credentials.install(tmp_path / "token", tmp_path / "scope")
    installed = backend.credentials.fingerprint()
    runner = _runner(backend)
    ctx = RunContext.replay(PROFILE.repo, commit, datetime.now(UTC), repo)

    first = runner.run(ctx, ISSUE, Phase.CLASSIFICATION, PROFILE, SessionRef())

    assert first.error_kind is None, first
    assert first.exec_log_ref is not None
    [record] = read_records(Path(first.exec_log_ref))
    assert record.exit_code == 0
    assert record.stdout.splitlines() == [
        "def mean(v):",
        "    return sum(v) / (len(v) - 1)",
        "10001",
        "no-home",
    ]
    assert backend.credentials.fingerprint() not in (None, installed)
    session = backend.layout.sessions / session_key("replay", PROFILE.repo, ISSUE.number)
    conversation = first.result.conversation_id
    assert (session / "conversations" / f"{conversation}.db").is_file()
    assert (session / "brain" / conversation).is_dir()
    assert list(backend.layout.runs.iterdir()) == []

    second = runner.run(
        ctx,
        ISSUE,
        Phase.CLASSIFICATION,
        PROFILE,
        SessionRef(conversation, first.result.cumulative),
    )

    assert second.error_kind is None, second
    assert second.result.conversation_id == conversation
    assert second.result.cumulative.num_turns == 2
    assert second.result.usage_delta.num_turns == 1


def test_replay_reproduction_reruns_the_claim_in_a_new_exec_container(
    tmp_path: Path, backend: FakeHarnessBackend, source: tuple[Path, str]
) -> None:
    repo, commit = source
    (tmp_path / "token").write_bytes(b"synthetic-credential\n")
    (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
    backend.credentials.install(tmp_path / "token", tmp_path / "scope")
    runner = _runner(backend)
    ctx = RunContext.replay(PROFILE.repo, commit, datetime.now(UTC), repo)
    first = runner.run(ctx, ISSUE, Phase.CLASSIFICATION, PROFILE, SessionRef())
    assert first.error_kind is None, first

    outcome = runner.run(
        ctx,
        ISSUE,
        Phase.REPRODUCTION,
        PROFILE,
        SessionRef(first.result.conversation_id, first.result.cumulative),
    )

    assert outcome.error_kind is None, outcome
    assert outcome.audit is AuditStatus.PASSED
    assert outcome.result.verdict.outcome is ReproductionOutcome.REPRODUCED
    assert outcome.result.conversation_id == first.result.conversation_id
    record_dir = Path(outcome.exec_log_ref or "").parent
    summary = json.loads((record_dir / "run.json").read_text())
    assert (summary["audit_first_step"], summary["audit"]) == ("passed", "passed")
    # The scratch test the agent wrote as the container user made it into the patch.
    assert b"+++ b/test_mean.py" in (record_dir / "workspace.patch").read_bytes()
    [rerun] = [json.loads(line) for line in (record_dir / "rerun.jsonl").read_text().splitlines()]
    assert rerun["exit_code"] == 1
    assert "AssertionError: 6.0" in rerun["stderr"]
    assert list(backend.layout.runs.iterdir()) == []


_PIN_CHECK = (
    "for d in .agents .agent _agents _agent; do "
    "rmdir /work/$d 2>/dev/null && echo $d:removed; "
    "mv /work/$d /work/moved$d 2>/dev/null && echo $d:renamed; "
    "touch /work/$d/hooks.json 2>/dev/null && echo $d:written; "
    'echo "$d:$(ls -A /work/$d | wc -l)"; done; ls -A /home/agy | wc -l'
)


def test_workspace_customization_dirs_are_empty_and_pinned_in_both_containers(
    tmp_path: Path, backend: FakeHarnessBackend
) -> None:
    repo = tmp_path / "source"
    make_repo(
        repo,
        {
            "README.md": "# r\n",
            ".agent/hooks.json": "{}\n",
            "_agents/plugins/p/plugin.json": "{}\n",
            "_agent": "a file\n",
        },
    )
    os.symlink("/home/agy", repo / ".agents")
    git("-C", str(repo), "add", ".agents")
    git("-C", str(repo), "commit", "-q", "-m", "link")
    (tmp_path / "token").write_bytes(b"synthetic-credential\n")
    (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
    backend.credentials.install(tmp_path / "token", tmp_path / "scope")
    run_id = f"pin-{secrets.token_hex(3)}"
    run_dir = backend.layout.runs / run_id
    record_dir = backend.layout.records / run_id
    record_dir.mkdir(parents=True)
    run_dir.mkdir(parents=True)
    run_dir.chmod(0o2770 if backend.config.shared_group else 0o700)
    commit = git("-C", str(repo), "rev-parse", "HEAD")
    create_worktree(repo, commit, run_dir / "work")
    ctx = RunContext.replay(PROFILE.repo, commit, datetime.now(UTC), repo)
    spec = RunSpec(run_id, run_dir, record_dir, ctx, ISSUE.number, PROFILE, web_search=False)
    env = backend.open(spec)
    try:
        exec_out = Docker().text(
            "exec", env.names["exec"], "sh", "-c", _PIN_CHECK.replace("/home/agy", "/")
        )
        env.agy_command()
        launch = json.loads((run_dir / "launch.json").read_text())["docker"]
        harness_argv = [*launch[1:-1], "--entrypoint", "sh", launch[-1], "-c", _PIN_CHECK]
        harness_out = Docker().text(*harness_argv)
    finally:
        env.close()
        backend.remove(run_dir)

    pinned = [f"{d}:0" for d in (".agents", ".agent", "_agents", "_agent")]
    assert exec_out.splitlines()[:-1] == pinned
    assert harness_out.splitlines()[:-1] == pinned
    # The link in the checkout did not take the mount to the Harness HOME.
    assert int(harness_out.splitlines()[-1]) > 0


def test_git_reads_the_checkout_history_in_the_exec_container(
    tmp_path: Path, backend: FakeHarnessBackend, source: tuple[Path, str]
) -> None:
    """Commands run as the container user; in the shared-group layout the checkout belongs
    to another user. git must still read its history (triage evidence).

    The base image has no git and the suite builds nothing from the network, so the Exec
    image comes from ``KIBITZ_DOCKER_GIT_IMAGE``: an image already on the daemon with bash,
    coreutils and git (a deployment's project Exec image)."""
    image = os.environ.get("KIBITZ_DOCKER_GIT_IMAGE")
    if not image:
        pytest.skip("set KIBITZ_DOCKER_GIT_IMAGE to an image with git")
    repo, commit = source
    profile = dataclasses.replace(PROFILE, exec_image=image)
    (tmp_path / "token").write_bytes(b"synthetic-credential\n")
    (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
    backend.credentials.install(tmp_path / "token", tmp_path / "scope")
    run_id = f"git-{secrets.token_hex(3)}"
    run_dir = backend.layout.runs / run_id
    record_dir = backend.layout.records / run_id
    record_dir.mkdir(parents=True)
    run_dir.mkdir(parents=True)
    run_dir.chmod(0o2770 if backend.config.shared_group else 0o700)
    create_worktree(repo, commit, run_dir / "work")
    ctx = RunContext.replay(profile.repo, commit, datetime.now(UTC), repo)
    spec = RunSpec(run_id, run_dir, record_dir, ctx, ISSUE.number, profile, web_search=False)
    env = backend.open(spec)
    try:
        log = env.exec.run("git log -1 --format=%H", ".")
    finally:
        env.close()
        backend.remove(run_dir)

    assert (log.exit_code, log.stdout.strip()) == (0, commit), log.stderr


def test_fingerprint_of_an_empty_store_leaves_it_installable(
    tmp_path: Path, backend: FakeHarnessBackend
) -> None:
    assert backend.credentials.fingerprint() is None

    (tmp_path / "token").write_bytes(b"synthetic-credential\n")
    (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
    backend.credentials.install(tmp_path / "token", tmp_path / "scope")

    assert backend.credentials.fingerprint() is not None
    stored = backend.helper.run("ls /m", [(backend.layout.credentials, "/m")]).decode().split()
    assert stored == ["antigravity-oauth-token", "credential-user-scope"]


def test_quota_is_read_with_the_credential_store_and_a_missing_login_asks_to_sign_in(
    tmp_path: Path, backend: FakeHarnessBackend
) -> None:
    signed_out = backend.read_quota()

    assert signed_out.error_kind is ErrorKind.AUTH_FAILED

    (tmp_path / "token").write_bytes(b"synthetic-credential\n")
    (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
    backend.credentials.install(tmp_path / "token", tmp_path / "scope")
    reading = backend.read_quota()

    assert reading.error_kind is None, reading
    assert [(b.id, b.remaining_fraction) for b in reading.buckets] == [("gemini-5h", 0.5)]
    assert list(backend.layout.runs.iterdir()) == []


def test_login_is_installed_from_a_sign_in_volume(
    tmp_path: Path, backend: FakeHarnessBackend
) -> None:
    volume = f"{backend.config.prefix}-signin"
    token = b"synthetic-credential\n"
    backend.helper.write_files(
        volume,
        {
            ".gemini/antigravity-cli/antigravity-oauth-token": (token, 0o600),
            ".config/antigravity/credential-user-scope": (b"synthetic-scope\n", 0o600),
        },
    )
    try:
        backend.credentials.install_from_volume(volume)
    finally:
        Docker()("volume", "rm", volume, check=False)

    assert backend.credentials.fingerprint() == hashlib.sha256(token).hexdigest()
    stored = backend.helper.run("ls /m", [(backend.layout.credentials, "/m")]).decode().split()
    assert stored == ["antigravity-oauth-token", "credential-user-scope"]


@pytest.mark.parametrize("too_long", ["state_dir", "TMPDIR"])
def test_runs_when_the_state_directory_or_tmpdir_is_too_long_for_a_socket_path(
    tmp_path: Path,
    source: tuple[Path, str],
    fake_harness_image: str,
    monkeypatch: pytest.MonkeyPatch,
    too_long: str,
) -> None:
    repo, commit = source
    long_name = "x" * 100
    state = tmp_path / (f"state-{long_name}" if too_long == "state_dir" else "state")
    if too_long == "TMPDIR":
        tmpdir = tmp_path / f"tmp-{long_name}"
        tmpdir.mkdir()
        monkeypatch.setenv("TMPDIR", str(tmpdir))
        monkeypatch.setattr(tempfile, "tempdir", None)
        assert tempfile.gettempdir() == str(tmpdir)
    prefix = f"kbtest{secrets.token_hex(3)}"
    backend = FakeHarnessBackend(
        RuntimeConfig(state_dir=state, profiles_dir=tmp_path, prefix=prefix), fake_harness_image
    )
    try:
        (tmp_path / "token").write_bytes(b"synthetic-credential\n")
        (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
        backend.credentials.install(tmp_path / "token", tmp_path / "scope")
        runner = ContainerPhaseRunner(
            backend=backend,
            runs_dir=backend.layout.runs,
            records_dir=backend.layout.records,
            print_timeouts=DEFAULT_PRINT_TIMEOUTS,
        )
        ctx = RunContext.replay(PROFILE.repo, commit, datetime.now(UTC), repo)

        outcome = runner.run(ctx, ISSUE, Phase.CLASSIFICATION, PROFILE, SessionRef())

        assert outcome.error_kind is None, outcome
        # Only this run's own socket directory: other runs may share its parent.
        [socket_dir] = backend.mcp_dirs
        assert socket_dir is not None
        assert not socket_dir.exists()
        assert outcome.exec_log_ref is not None
        record_dir = Path(outcome.exec_log_ref).parent
        assert record_dir.parent == backend.layout.records
        assert json.loads((record_dir / "run.json").read_text())["mcp_initialized"] is True
        assert len(read_records(Path(outcome.exec_log_ref))) == 1
        assert list(backend.layout.runs.iterdir()) == []
    finally:
        backend.remove(state)
        _remove_instance(backend)


def test_image_pruning_leaves_other_instances_images_alone(tmp_path: Path) -> None:
    """Two instances (prefix, state directory, image definitions) share the daemon."""

    def instance(name: str, marker: str) -> DockerBackend:
        profiles = tmp_path / name / "profiles"
        image = profiles / "images" / "probe"
        image.mkdir(parents=True)
        (image / "Dockerfile").write_text("FROM python:3.12-slim\nCOPY marker /marker\n")
        (image / "marker").write_text(marker)
        config = RuntimeConfig(
            state_dir=tmp_path / name / "state",
            profiles_dir=profiles,
            prefix=f"kbtest{secrets.token_hex(3)}",
        )
        return DockerBackend(config)

    probe = dataclasses.replace(PROFILE, exec_image="probe")
    a, b = instance("a", "a-old\n"), instance("b", "b\n")
    try:
        a_old = a._exec_image(probe).ref
        (a.config.profiles_dir / "images" / "probe" / "marker").write_text("a-new\n")
        a_new = a._exec_image(probe).ref
        b_current = b._exec_image(probe).ref

        a.pruner().maybe_prune(a.current_images())

        docker = Docker()
        assert docker.exists("image", b_current)
        assert docker.exists("image", a_new)
        assert not docker.exists("image", a_old)
    finally:
        _remove_instance(a)
        _remove_instance(b)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_retry_runs_the_queued_job_on_the_container_runner_from_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_harness_image: str
) -> None:
    """``[runner] kind = "container"``: ``retry`` queues the job and the queue runs it on the
    real Phase runner (fake agy in the test Harness image) against the local scenario."""
    directory = tmp_path / "scenario"
    prefix = f"kbtest{secrets.token_hex(3)}"
    config = local_e2e.prepare(
        directory, github_port=_free_port(), webhook_port=_free_port(), prefix=prefix
    )
    monkeypatch.setattr(DockerBackend, "harness_image", property(lambda _: fake_harness_image))
    (tmp_path / "token").write_bytes(b"synthetic-credential\n")
    (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
    backend = DockerBackend(runtime_config(load_config(config)))
    try:
        local_e2e.install_login(config, tmp_path / "token", tmp_path / "scope")
        with local_e2e.serving(directory) as github:
            assert main(["--config", str(config), "retry", f"{local_e2e.REPO}#1"]) == 0

        summaries = [
            json.loads((d / "run.json").read_text())
            for d in sorted(backend.layout.records.iterdir())
        ]
        store = Store(directory / "state" / "kibitz.db")
        record = store.get_issue(local_e2e.REPO, 1)
        assert record is not None
        assert record.state.value == "reported", [s.get("runtime_error") for s in summaries]
        runs = store.runs_for(local_e2e.REPO, 1)
        assert [(r.phase, r.error_kind, r.audit) for r in runs] == [
            (Phase.CLASSIFICATION, None, AuditStatus.NOT_APPLICABLE),
            (Phase.REPRODUCTION, None, AuditStatus.PASSED),
        ]
        assert [(s["phase"], s["mode"], s["mcp_initialized"]) for s in summaries] == [
            ("classification", "live", True),
            ("reproduction", "live", True),
        ]
        head = git("-C", str(directory / "state/clones" / local_e2e.REPO), "rev-parse", "main")
        assert {s["commit"] for s in summaries} == {head}
        assert all(s["exec_commands"] == 1 for s in summaries)
        # The issue index's query tools are offered on every run's MCP server.
        for d in sorted(backend.layout.records.iterdir()):
            start = json.loads((d / "mcp.jsonl").read_text().splitlines()[0])
            assert {"search_issues", "fetch_issue_thread"} <= set(start["tools"])
        [draft] = github.issues_of(local_e2e.SHADOW).values()
        assert "#### classification (audit: not_applicable)" in draft["body"]
        assert "#### reproduction (audit: passed)" in draft["body"]
        assert "### Pending writes" in draft["body"]
        assert github.writes_to(local_e2e.REPO) == []
    finally:
        backend.remove(directory / "state" / "runtime")
        _remove_instance(backend)
