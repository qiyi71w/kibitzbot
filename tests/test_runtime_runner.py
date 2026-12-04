"""ContainerPhaseRunner with a fake backend: real worktrees, launcher and AgyHarness, with the
containers replaced by the Harness fake replaying a recording."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from kibitzbot.context import RunContext
from kibitzbot.harness import SoftDenialBasis
from kibitzbot.harness.agy import DEFAULT_PRINT_TIMEOUTS
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import NEEDS_INFO, Platform, ProjectProfile, WriteStage
from kibitzbot.runner import SessionRef
from kibitzbot.runtime.docker import DockerError
from kibitzbot.runtime.execution import ExecRecord
from kibitzbot.runtime.phase_runner import ContainerPhaseRunner, RunSpec
from kibitzbot.testing.fake_agy import fake_agy_command
from kibitzbot.testing.fake_runner import classification_verdict
from kibitzbot.verdict import ClassificationVerdict, Primary

RECORDINGS = Path(__file__).parent / "fixtures" / "agy"
CONVERSATION = "00000000-0000-4000-8000-0000000005a1"
ISSUE = Issue(
    7, "mean() is wrong", "mean([2, 4]) gives 6.0", "reporter", datetime(2026, 12, 1, tzinfo=UTC)
)


def _profile(*platforms: Platform) -> ProjectProfile:
    return ProjectProfile(
        repo="example/calc",
        exec_image="python:3.12-slim",
        reproduction_platforms=platforms or (Platform.LINUX,),
        label_map={**{p.value: None for p in Primary}, NEEDS_INFO: None},
        write_stage=WriteStage.SHADOW,
    )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, str]:
    """A repository whose first commit is the run's commit; a later commit changes calc.py."""
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "calc.py").write_text("def mean(v):\n    return sum(v) / (len(v) - 1)\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "first")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text("def mean(v):\n    return sum(v) / len(v)\n")
    _git(repo, "commit", "-q", "-am", "fix")
    return repo, first


def _recording(
    directory: Path, verdict: ClassificationVerdict, steps: Sequence[Mapping[str, Any]] = ()
) -> Path:
    directory.mkdir(parents=True)
    output = {
        **asdict(verdict),
        "primary": verdict.primary.value,
        "priority": verdict.priority.value,
        "code_refs": list(verdict.code_refs),
    }
    events: list[dict[str, Any]] = [{"event": "init", "conversation_id": CONVERSATION, "init": {}}]
    for index, step in enumerate(steps, start=2):
        events.append({"event": "step_update", "step_update": {"step_index": index, **step}})
    events.append(
        {
            "event": "result",
            "result": {
                "conversation_id": CONVERSATION,
                "status": "SUCCESS",
                "structured_output": output,
                "usage": {"input_tokens": 10, "total_tokens": 12},
                "duration_seconds": 3.0,
                "num_turns": 1,
            },
        }
    )
    (directory / "stdout").write_text("".join(json.dumps(e) + "\n" for e in events))
    (directory / "stderr").write_text("")
    (directory / "meta.json").write_text('{"exit_code": 0}')
    return directory


def _read(path: str) -> dict[str, Any]:
    return {
        "state": "DONE",
        "step_type": "tool",
        "tool_name": "read_file",
        "tool_info": {"name": "read_file", "parameters": {"Path": path}, "output": "…"},
    }


class FakeEnvironment:
    def __init__(self, spec: RunSpec, recording: Path, invocation: Path, initialized: bool) -> None:
        self.agent = f"kibitz-{spec.run_id}"
        self.log_dir = spec.run_dir / "out"
        self.launcher_home = spec.run_dir / "launcher"
        self.log_dir.mkdir()
        self.launcher_home.mkdir()
        self._spec = spec
        self._recording = recording
        self._invocation = invocation
        self._initialized = initialized
        self.closed = False

    def agy_command(self) -> tuple[str, ...]:
        launch = self._spec.run_dir / "launch.json"
        launch.write_text(
            json.dumps(
                {
                    "docker": list(fake_agy_command(self._recording, self._invocation)),
                    "env": {"PATH": os.environ["PATH"]},
                    "log_dir": str(self.log_dir),
                    "log_mount": str(self.log_dir),
                    "tee_dir": str(self._spec.record_dir),
                }
            )
        )
        return (sys.executable, "-m", "kibitzbot.runtime.launch", str(launch))

    def mcp_initialized(self) -> bool:
        return self._initialized

    def evidence(self) -> Mapping[str, Any]:
        return {}

    def close(self) -> None:
        self.closed = True


class FakeBackend:
    def __init__(
        self,
        recording: Path,
        invocation: Path,
        *,
        initialized: bool = True,
        records: Sequence[ExecRecord] = (),
        error: Exception | None = None,
    ) -> None:
        self._recording = recording
        self._invocation = invocation
        self._initialized = initialized
        self._records = records
        self._error = error
        self.specs: list[RunSpec] = []
        self.checked_out: dict[str, str] = {}
        self.environments: list[FakeEnvironment] = []
        self.removed: list[Path] = []

    def open(self, spec: RunSpec) -> FakeEnvironment:
        self.specs.append(spec)
        self.checked_out = {p.name: p.read_text() for p in spec.worktree.iterdir() if p.is_file()}
        if self._error is not None:
            raise self._error
        with (spec.record_dir / "exec.jsonl").open("a") as f:
            for record in self._records:
                f.write(json.dumps(asdict(record)) + "\n")
        environment = FakeEnvironment(spec, self._recording, self._invocation, self._initialized)
        self.environments.append(environment)
        return environment

    def remove(self, path: Path) -> None:
        self.removed.append(path)
        shutil.rmtree(path)


def _runner(tmp_path: Path, backend: FakeBackend) -> ContainerPhaseRunner:
    return ContainerPhaseRunner(
        backend=backend,
        runs_dir=tmp_path / "runs",
        records_dir=tmp_path / "records",
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )


def _replay(source: Path, commit: str) -> RunContext:
    return RunContext.replay("example/calc", commit, datetime(2026, 12, 1, tzinfo=UTC), source)


def _summary(tmp_path: Path) -> dict[str, Any]:
    [record_dir] = (tmp_path / "records").iterdir()
    return json.loads((record_dir / "run.json").read_text())


def test_replay_run_works_on_the_given_commit_and_leaves_only_its_record(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    repo, first = source
    backend = FakeBackend(
        _recording(tmp_path / "rec", classification_verdict(needs_reproduction=False)),
        tmp_path / "invocation.json",
    )

    outcome = _runner(tmp_path, backend).run(
        _replay(repo, first), ISSUE, Phase.CLASSIFICATION, _profile(), SessionRef()
    )

    assert outcome.error_kind is None
    assert isinstance(outcome.result.verdict, ClassificationVerdict)
    assert outcome.audit is AuditStatus.NOT_APPLICABLE
    assert backend.checked_out == {"calc.py": "def mean(v):\n    return sum(v) / (len(v) - 1)\n"}
    [spec] = backend.specs
    assert spec.web_search is False
    assert backend.environments[0].closed
    assert backend.removed == [spec.run_dir]
    assert list((tmp_path / "runs").iterdir()) == []
    argv = json.loads((tmp_path / "invocation.json").read_text())["argv"]
    assert argv[argv.index("--agent") + 1] == f"kibitz-{spec.run_id}"
    assert argv[argv.index("--model") + 1] == "gemini-4-hydrogen-medium"
    summary = _summary(tmp_path)
    assert summary["mode"] == "replay"
    assert summary["checkout"] == first
    assert summary["conversation_id"] == CONVERSATION
    assert outcome.exec_log_ref == str(tmp_path / "records" / spec.run_id / "exec.jsonl")


def test_worktree_has_no_remote_and_no_path_back_to_the_source(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    repo, first = source
    seen: dict[str, str] = {}

    class Inspecting(FakeBackend):
        def open(self, spec: RunSpec) -> FakeEnvironment:
            seen["remotes"] = _git(spec.worktree, "remote")
            seen["alternates"] = str((spec.worktree / ".git/objects/info/alternates").exists())
            seen["head"] = _git(spec.worktree, "rev-parse", "HEAD")
            return super().open(spec)

    backend = Inspecting(
        _recording(tmp_path / "rec", classification_verdict(needs_reproduction=False)),
        tmp_path / "invocation.json",
    )
    _runner(tmp_path, backend).run(
        _replay(repo, first), ISSUE, Phase.CLASSIFICATION, _profile(), SessionRef()
    )

    assert seen == {"remotes": "", "alternates": "False", "head": first}


def test_without_the_mcp_handshake_the_phase_fails_as_harness_error(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    repo, first = source
    backend = FakeBackend(
        _recording(tmp_path / "rec", classification_verdict(needs_reproduction=False)),
        tmp_path / "invocation.json",
        initialized=False,
    )

    outcome = _runner(tmp_path, backend).run(
        _replay(repo, first), ISSUE, Phase.CLASSIFICATION, _profile(), SessionRef()
    )

    assert outcome.error_kind is ErrorKind.HARNESS_ERROR
    assert outcome.failed
    assert _summary(tmp_path)["mcp_initialized"] is False


@pytest.mark.parametrize("commit", ["missing", "unknown-commit"])
def test_environment_preparation_failures_are_runtime_errors_and_clean_up(
    tmp_path: Path, source: tuple[Path, str], commit: str
) -> None:
    repo, first = source
    backend = FakeBackend(
        RECORDINGS / "classification-success",
        tmp_path / "invocation.json",
        error=DockerError("network create failed") if commit == "missing" else None,
    )
    ctx = _replay(repo, first if commit == "missing" else "0" * 40)

    outcome = _runner(tmp_path, backend).run(
        ctx, ISSUE, Phase.CLASSIFICATION, _profile(), SessionRef()
    )

    assert outcome.error_kind is ErrorKind.RUNTIME_ERROR
    assert outcome.result is None
    assert list((tmp_path / "runs").iterdir()) == []
    assert "runtime_error" in _summary(tmp_path)


def test_web_search_voids_a_replay_phase(tmp_path: Path, source: tuple[Path, str]) -> None:
    repo, first = source
    backend = FakeBackend(RECORDINGS / "search-web-step", tmp_path / "invocation.json")

    outcome = _runner(tmp_path, backend).run(
        _replay(repo, first), ISSUE, Phase.CLASSIFICATION, _profile(), SessionRef()
    )

    assert outcome.error_kind is ErrorKind.SOFT_DENIED
    assert {d.basis for d in outcome.result.soft_denials} == {
        SoftDenialBasis.WEB_SEARCH_NOT_ALLOWED
    }


def test_web_search_in_a_live_phase_is_kept_and_its_query_recorded(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    repo, first = source
    backend = FakeBackend(RECORDINGS / "search-web-step", tmp_path / "invocation.json")

    outcome = _runner(tmp_path, backend).run(
        RunContext.live("example/calc", first, repo),
        ISSUE,
        Phase.CLASSIFICATION,
        _profile(),
        SessionRef(),
    )

    assert outcome.error_kind is None
    assert backend.specs[0].web_search is True
    assert _summary(tmp_path)["search_web"] == [{"query": "example domain iana"}]


STATIC = classification_verdict(
    needs_reproduction=True,
    static_findings="mean() divides by len - 1.",
    code_refs=("calc.py:2",),
)


@pytest.mark.parametrize(
    ("platforms", "verdict", "steps", "records", "audit"),
    [
        ((Platform.WINDOWS,), STATIC, [_read("/work/calc.py")], [], AuditStatus.PASSED),
        (
            (Platform.WINDOWS,),
            STATIC,
            [],
            [ExecRecord("cat calc.py", ".", 0, False, "", "", 0.1, "t")],
            AuditStatus.PASSED,
        ),
        ((Platform.WINDOWS,), STATIC, [], [], AuditStatus.FAILED),
        ((Platform.LINUX,), STATIC, [], [], AuditStatus.NOT_APPLICABLE),
    ],
)
def test_static_evidence_audit_runs_when_no_executable_platform_can_reproduce(
    tmp_path: Path,
    source: tuple[Path, str],
    platforms: tuple[Platform, ...],
    verdict: ClassificationVerdict,
    steps: list[dict[str, Any]],
    records: list[ExecRecord],
    audit: AuditStatus,
) -> None:
    repo, first = source
    backend = FakeBackend(
        _recording(tmp_path / "rec", verdict, steps), tmp_path / "invocation.json", records=records
    )

    outcome = _runner(tmp_path, backend).run(
        _replay(repo, first), ISSUE, Phase.CLASSIFICATION, _profile(*platforms), SessionRef()
    )

    assert outcome.error_kind is None
    assert outcome.audit is audit
