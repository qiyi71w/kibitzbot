"""The Docker run environment end to end, with a fake agy in a test Harness image.

Skipped unless ``KIBITZ_DOCKER=1``: needs a Docker daemon and builds two small images
(test Harness image, kibitzbot infra image). No model call, no network beyond the
daemon's base image ``python:3.12-slim``.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kibitzbot.context import RunContext
from kibitzbot.harness.agy import DEFAULT_PRINT_TIMEOUTS
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, Phase
from kibitzbot.profile import NEEDS_INFO, Platform, ProjectProfile, WriteStage
from kibitzbot.runner import SessionRef
from kibitzbot.runtime.docker import Docker
from kibitzbot.runtime.environment import DockerBackend, RuntimeConfig, session_key
from kibitzbot.runtime.execution import read_records
from kibitzbot.runtime.phase_runner import ContainerPhaseRunner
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


class FakeHarnessBackend(DockerBackend):
    @property
    def harness_image(self) -> str:
        tag = "kibitz-test-fake-harness:latest"
        Docker()("build", "--tag", tag, str(FAKE_HARNESS), timeout=900)
        return tag


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[FakeHarnessBackend]:
    prefix = f"kbtest{secrets.token_hex(3)}"
    config = RuntimeConfig(state_dir=tmp_path / "state", profiles_dir=tmp_path, prefix=prefix)
    backend = FakeHarnessBackend(config)
    try:
        yield backend
    finally:
        docker = Docker()
        backend.remove(tmp_path / "state")
        for kind in ("container", "network", "volume"):
            names = docker.text(kind, "ls", "-q", "--filter", f"name={prefix}")
            assert names == "" or kind == "volume", f"{kind}s left behind: {names}"
        docker("volume", "rm", f"{prefix}-credentials", f"{prefix}-sessions", check=False)


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "source"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / "calc.py").write_text("def mean(v):\n    return sum(v) / (len(v) - 1)\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "first"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return repo, head.stdout.strip()


def test_runs_persist_credential_and_conversation_and_record_commands(
    tmp_path: Path, backend: FakeHarnessBackend, source: tuple[Path, str]
) -> None:
    repo, commit = source
    (tmp_path / "token").write_bytes(b"synthetic-credential\n")
    (tmp_path / "scope").write_bytes(b"synthetic-scope\n")
    backend.credentials.install(tmp_path / "token", tmp_path / "scope")
    installed = backend.credentials.fingerprint()
    runner = ContainerPhaseRunner(
        backend=backend,
        runs_dir=backend.layout.runs,
        records_dir=backend.layout.records,
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )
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
    runner = ContainerPhaseRunner(
        backend=backend,
        runs_dir=backend.layout.runs,
        records_dir=backend.layout.records,
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )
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
