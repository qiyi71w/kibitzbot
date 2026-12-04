"""ContainerPhaseRunner with a fake backend: real worktrees, launcher and AgyHarness, with the
containers replaced by the Harness fake replaying a recording."""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from conftest import TARGET, Env
from kibitzbot.context import RunContext
from kibitzbot.harness import SoftDenialBasis
from kibitzbot.harness.agy import DEFAULT_PRINT_TIMEOUTS
from kibitzbot.issue import Issue
from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.profile import NEEDS_INFO, Platform, ProjectProfile, WriteStage
from kibitzbot.runner import PhaseOutcome, SessionRef
from kibitzbot.runtime.docker import Docker, DockerError
from kibitzbot.runtime.environment import DockerBackend, RuntimeConfig
from kibitzbot.runtime.execution import Captured, ExecRecord
from kibitzbot.runtime.phase_runner import ContainerPhaseRunner, RerunSpec, RunSpec
from kibitzbot.testing.fake_agy import fake_agy_command
from kibitzbot.testing.fake_runner import (
    classification_verdict,
    follow_up_verdict,
    reproduction_verdict,
)
from kibitzbot.testing.repos import git, make_repo
from kibitzbot.verdict import (
    ClassificationVerdict,
    Primary,
    ReproductionCommand,
    ReproductionOutcome,
    ReproductionVerdict,
    Verdict,
)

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


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, str]:
    """A repository whose first commit is the run's commit; a later commit changes calc.py."""
    repo = tmp_path / "source"
    first = make_repo(repo, {"calc.py": "def mean(v):\n    return sum(v) / (len(v) - 1)\n"})
    (repo / "calc.py").write_text("def mean(v):\n    return sum(v) / len(v)\n")
    git("-C", str(repo), "commit", "-q", "-am", "fix")
    return repo, first


def _recording(directory: Path, verdict: Verdict, steps: Sequence[Mapping[str, Any]] = ()) -> Path:
    directory.mkdir(parents=True)
    output = json.loads(json.dumps(asdict(verdict)))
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


class FakeSandbox:
    """The re-run's Exec container: returns a canned result per command."""

    def __init__(self, spec: RerunSpec, results: Mapping[str, Captured]) -> None:
        self.spec = spec
        self.files = {
            str(p.relative_to(spec.worktree)): p.read_text()
            for p in spec.worktree.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(spec.worktree).parts
        }
        self._results = results
        self.ran: list[tuple[str, str]] = []
        self.closed = False

    def run(self, command: str, cwd: str) -> Captured:
        self.ran.append((command, cwd))
        return self._results[command]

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
        agent_files: Mapping[str, str] | None = None,
        rerun: Mapping[str, Captured] | Exception | None = None,
    ) -> None:
        self._recording = recording
        self._invocation = invocation
        self._initialized = initialized
        self._records = records
        self._error = error
        self._agent_files = agent_files or {}
        self._rerun = rerun
        self.specs: list[RunSpec] = []
        self.checked_out: dict[str, str] = {}
        self.environments: list[FakeEnvironment] = []
        self.sandboxes: list[FakeSandbox] = []
        self.removed: list[Path] = []

    def open(self, spec: RunSpec) -> FakeEnvironment:
        self.specs.append(spec)
        self.checked_out = {p.name: p.read_text() for p in spec.worktree.iterdir() if p.is_file()}
        if self._error is not None:
            raise self._error
        # What the agent writes into the checkout during the phase.
        for name, text in self._agent_files.items():
            (spec.worktree / name).parent.mkdir(parents=True, exist_ok=True)
            (spec.worktree / name).write_text(text)
        with (spec.record_dir / "exec.jsonl").open("a") as f:
            for record in self._records:
                f.write(json.dumps(asdict(record)) + "\n")
        environment = FakeEnvironment(spec, self._recording, self._invocation, self._initialized)
        self.environments.append(environment)
        return environment

    def open_exec(self, spec: RerunSpec) -> FakeSandbox:
        if isinstance(self._rerun, Exception):
            raise self._rerun
        assert self._rerun is not None, "no re-run expected"
        sandbox = FakeSandbox(spec, self._rerun)
        self.sandboxes.append(sandbox)
        return sandbox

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
            seen["remotes"] = git("-C", str(spec.worktree), "remote")
            seen["alternates"] = str((spec.worktree / ".git/objects/info/alternates").exists())
            seen["head"] = git("-C", str(spec.worktree), "rev-parse", "HEAD")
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
            [ExecRecord("cat calc.py", ".", 0, False, "def mean(v):\n", "", 0.1, "t")],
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


REPRO_COMMAND = "python3 test_mean.py"
REPRO_TEST = "import calc\nassert calc.mean([2, 4]) == 3.0, calc.mean([2, 4])\n"
ASSERTION = (
    'Traceback (most recent call last):\n  File "test_mean.py", line 2\nAssertionError: 6.0\n'
)
X11 = "Error: Can't connect to X11 window server using ':0'\n"
REPRODUCED = reproduction_verdict(
    commands=(ReproductionCommand(REPRO_COMMAND, 1, "AssertionError: 6.0"),),
    suspected_location=("calc.py:mean",),
)


def _exec_record(stderr: str = ASSERTION) -> ExecRecord:
    return ExecRecord(REPRO_COMMAND, ".", 1, False, "", stderr, 0.2, "t")


def _reproduction(
    tmp_path: Path,
    verdict: ReproductionVerdict = REPRODUCED,
    *,
    records: Sequence[ExecRecord] = (),
    rerun: Mapping[str, Captured] | Exception | None = None,
) -> FakeBackend:
    return FakeBackend(
        _recording(tmp_path / "rec", verdict),
        tmp_path / "invocation.json",
        records=records,
        agent_files={"test_mean.py": REPRO_TEST},
        rerun=rerun,
    )


def _run_reproduction(tmp_path: Path, backend: FakeBackend, ctx: RunContext) -> PhaseOutcome:
    return _runner(tmp_path, backend).run(
        ctx, ISSUE, Phase.REPRODUCTION, _profile(), SessionRef(CONVERSATION)
    )


def test_replay_reproduction_passes_both_audit_steps(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    repo, first = source
    backend = _reproduction(
        tmp_path,
        records=[_exec_record()],
        rerun={REPRO_COMMAND: Captured(1, False, "", ASSERTION, 0.2)},
    )

    outcome = _run_reproduction(tmp_path, backend, _replay(repo, first))

    assert outcome.error_kind is None
    assert outcome.audit is AuditStatus.PASSED
    assert outcome.result.verdict == REPRODUCED
    # The Classification's conversation continues, with this run's whitelisted agent.
    argv = json.loads((tmp_path / "invocation.json").read_text())["argv"]
    assert argv[argv.index("--conversation") + 1] == CONVERSATION
    assert argv[argv.index("--agent") + 1] == f"kibitz-{backend.specs[0].run_id}"
    assert "--model" not in argv
    # The re-run: a clean checkout of the same commit plus the agent's file, a new sandbox.
    [sandbox] = backend.sandboxes
    assert sandbox.files == {
        "calc.py": "def mean(v):\n    return sum(v) / (len(v) - 1)\n",
        "test_mean.py": REPRO_TEST,
    }
    assert sandbox.ran == [(REPRO_COMMAND, ".")]
    assert sandbox.closed
    assert backend.environments[0].closed
    assert sandbox.spec.worktree.is_relative_to(backend.specs[0].run_dir)
    assert list((tmp_path / "runs").iterdir()) == []
    summary = _summary(tmp_path)
    assert (summary["audit_first_step"], summary["audit"]) == ("passed", "passed")
    record_dir = tmp_path / "records" / backend.specs[0].run_id
    assert b"test_mean.py" in (record_dir / "workspace.patch").read_bytes()
    [rerun] = [json.loads(line) for line in (record_dir / "rerun.jsonl").read_text().splitlines()]
    assert (rerun["command"], rerun["exit_code"]) == (REPRO_COMMAND, 1)


def test_replay_rerun_failing_differently_downgrades_to_not_reproduced(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    repo, first = source
    backend = _reproduction(
        tmp_path,
        records=[_exec_record()],
        rerun={REPRO_COMMAND: Captured(1, False, "", X11, 0.2)},
    )

    outcome = _run_reproduction(tmp_path, backend, _replay(repo, first))

    assert outcome.error_kind is None
    assert outcome.audit is AuditStatus.FAILED
    assert outcome.result.verdict.outcome is ReproductionOutcome.NOT_REPRODUCED
    assert outcome.result.verdict.commands == REPRODUCED.commands
    summary = _summary(tmp_path)
    assert summary["downgraded"] is True
    assert summary["audit_problems"] == [
        "re-run of command 1 lacks excerpt line 'AssertionError: 6.0'"
    ]


def test_replay_rerun_that_cannot_start_fails_the_audit_not_the_phase(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    repo, first = source
    backend = _reproduction(
        tmp_path, records=[_exec_record()], rerun=DockerError("network create failed")
    )

    outcome = _run_reproduction(tmp_path, backend, _replay(repo, first))

    assert outcome.error_kind is None
    assert outcome.audit is AuditStatus.FAILED
    assert outcome.result.verdict.outcome is ReproductionOutcome.NOT_REPRODUCED
    assert "network create failed" in _summary(tmp_path)["rerun_error"]
    assert list((tmp_path / "runs").iterdir()) == []


def test_replay_rerun_of_too_large_workspace_changes_fails_the_audit_with_the_reason(
    tmp_path: Path, source: tuple[Path, str]
) -> None:
    repo, first = source
    backend = _reproduction(
        tmp_path,
        records=[_exec_record()],
        rerun={REPRO_COMMAND: Captured(1, False, "", ASSERTION, 0.2)},
    )
    runner = replace(_runner(tmp_path, backend), patch_max_bytes=10)

    outcome = runner.run(
        _replay(repo, first), ISSUE, Phase.REPRODUCTION, _profile(), SessionRef(CONVERSATION)
    )

    assert outcome.error_kind is None
    assert outcome.audit is AuditStatus.FAILED
    assert outcome.result.verdict.outcome is ReproductionOutcome.NOT_REPRODUCED
    [problem] = _summary(tmp_path)["audit_problems"]
    assert problem.startswith(
        "the agent's workspace changes are too large: more than 10000 new or changed files "
        "or 10 bytes"
    )
    assert backend.sandboxes == []
    record_dir = tmp_path / "records" / backend.specs[0].run_id
    assert not (record_dir / "workspace.patch").exists()
    assert list((tmp_path / "runs").iterdir()) == []


@pytest.mark.parametrize(
    ("records", "audit", "outcome"),
    [
        ([_exec_record()], AuditStatus.PASSED, ReproductionOutcome.REPRODUCED),
        ([], AuditStatus.FAILED, ReproductionOutcome.NOT_REPRODUCED),
        ([_exec_record(stderr=X11)], AuditStatus.FAILED, ReproductionOutcome.NOT_REPRODUCED),
    ],
    ids=["confirmed", "no-execution-record", "same-exit-code-other-error"],
)
def test_live_reproduction_is_audited_against_the_execution_record_only(
    tmp_path: Path,
    source: tuple[Path, str],
    records: list[ExecRecord],
    audit: AuditStatus,
    outcome: ReproductionOutcome,
) -> None:
    repo, first = source
    backend = _reproduction(tmp_path, records=records)

    result = _run_reproduction(tmp_path, backend, RunContext.live("example/calc", first, repo))

    assert result.error_kind is None
    assert result.audit is audit
    assert result.result.verdict.outcome is outcome
    assert backend.sandboxes == []


@pytest.mark.parametrize(
    ("changes", "error_kind"),
    [
        pytest.param({}, None, id="reproduced"),
        pytest.param(
            {
                "outcome": ReproductionOutcome.NOT_REPRODUCED,
                "commands": (),
                "unable_reason": "The reporter's file was not attached.",
            },
            None,
            id="not-reproduced",
        ),
        pytest.param(
            {
                "outcome": ReproductionOutcome.PLATFORM_UNAVAILABLE,
                "commands": (),
                "required_platform": "windows",
                "static_findings": "Only the Windows registry path is affected.",
            },
            None,
            id="platform-unavailable",
        ),
        pytest.param(
            {"outcome": ReproductionOutcome.NEEDS_INFO, "commands": (), "missing_info": ("SGF",)},
            None,
            id="needs-info",
        ),
        pytest.param(
            {
                "outcome": ReproductionOutcome.PLATFORM_UNAVAILABLE,
                "commands": (),
                "static_findings": "Only the Windows registry path is affected.",
            },
            ErrorKind.SCHEMA_INVALID,
            id="platform-unavailable-without-platform",
        ),
        pytest.param(
            {
                "outcome": ReproductionOutcome.PLATFORM_UNAVAILABLE,
                "commands": (),
                "required_platform": "windows",
                "static_findings": " ",
            },
            ErrorKind.SCHEMA_INVALID,
            id="platform-unavailable-without-findings",
        ),
        pytest.param(
            {"outcome": ReproductionOutcome.NEEDS_INFO, "commands": (), "missing_info": ("",)},
            ErrorKind.SCHEMA_INVALID,
            id="needs-info-without-missing-info",
        ),
    ],
)
def test_each_outcome_validates_with_the_fields_it_needs(
    tmp_path: Path,
    source: tuple[Path, str],
    changes: dict[str, Any],
    error_kind: ErrorKind | None,
) -> None:
    repo, first = source
    verdict = replace(REPRODUCED, **changes)
    backend = _reproduction(tmp_path, verdict, records=[_exec_record()])

    outcome = _run_reproduction(tmp_path, backend, RunContext.live("example/calc", first, repo))

    assert outcome.error_kind is error_kind
    if error_kind is None:
        assert outcome.result.verdict.outcome is verdict.outcome
    else:
        assert outcome.result.verdict is None


@pytest.mark.parametrize(
    "changes",
    [
        {
            "outcome": ReproductionOutcome.PLATFORM_UNAVAILABLE,
            "required_platform": "windows",
            "static_findings": "Only the Windows registry path is affected.",
        },
        {"outcome": ReproductionOutcome.NEEDS_INFO, "missing_info": ("SGF",)},
    ],
    ids=["platform-unavailable", "needs-info"],
)
@pytest.mark.parametrize(
    ("records", "audit", "outcome"),
    [
        ([_exec_record()], AuditStatus.PASSED, None),
        ([_exec_record(stderr=X11)], AuditStatus.FAILED, ReproductionOutcome.NOT_REPRODUCED),
    ],
    ids=["confirmed", "unconfirmed"],
)
def test_commands_claimed_with_any_outcome_are_audited(
    tmp_path: Path,
    source: tuple[Path, str],
    changes: dict[str, Any],
    records: list[ExecRecord],
    audit: AuditStatus,
    outcome: ReproductionOutcome | None,
) -> None:
    repo, first = source
    verdict = replace(REPRODUCED, **changes)
    # No re-run is expected: only a reproduced claim has the second step.
    backend = _reproduction(tmp_path, verdict, records=records)

    result = _run_reproduction(tmp_path, backend, _replay(repo, first))

    assert result.error_kind is None
    assert result.audit is audit
    assert result.result.verdict.outcome is (outcome or verdict.outcome)
    summary = _summary(tmp_path)
    assert summary.get("downgraded", False) is (audit is AuditStatus.FAILED)
    assert bool(summary["audit_problems"]) is (audit is AuditStatus.FAILED)


@pytest.mark.parametrize(
    ("phase", "language", "expected"),
    [
        (Phase.CLASSIFICATION, "ja", "written in `ja`,"),
        (Phase.CLASSIFICATION, None, "written in `reply_language`,"),
        (Phase.REPRODUCTION, "ja", "for the Reporter in `ja` describing"),
        (Phase.FOLLOW_UP, "ja", "the reply for the Reporter in `ja`,"),
    ],
)
def test_explanations_are_asked_for_in_the_profile_reply_language(
    tmp_path: Path,
    source: tuple[Path, str],
    phase: Phase,
    language: str | None,
    expected: str,
) -> None:
    repo, first = source
    verdict = {
        Phase.CLASSIFICATION: classification_verdict(needs_reproduction=False),
        Phase.REPRODUCTION: REPRODUCED,
        Phase.FOLLOW_UP: follow_up_verdict(),
    }[phase]
    backend = FakeBackend(_recording(tmp_path / "rec", verdict), tmp_path / "invocation.json")
    profile = replace(_profile(), reply_language=language)

    _runner(tmp_path, backend).run(_replay(repo, first), ISSUE, phase, profile, SessionRef())

    argv = json.loads((tmp_path / "invocation.json").read_text())["argv"]
    assert expected in argv[argv.index("-p") + 1]


def test_docker_unavailable_fails_each_phase_as_runtime_error_and_the_queue_goes_on(
    env: Env, tmp_path: Path
) -> None:
    """The daemon is down from the start: preparing the containers fails, and so does the
    run directory's removal (it needs a helper container)."""
    state = tmp_path / "runtime"
    backend = DockerBackend(
        RuntimeConfig(
            state_dir=state,
            profiles_dir=env.profiles,
            docker=Docker(binary=shutil.which("false") or "false"),
        )
    )
    runner = ContainerPhaseRunner(
        backend=backend,
        runs_dir=backend.layout.runs,
        records_dir=backend.layout.records,
        print_timeouts=DEFAULT_PRINT_TIMEOUTS,
    )
    env.start(runner=runner)
    env.open_issue(1)
    env.open_issue(2)

    env.step()

    for number in (1, 2):
        record = env.store.get_issue(TARGET, number)
        assert record is not None
        assert (record.state.value, record.last_error) == (
            "failed",
            "classification: runtime_error",
        )
    summaries = [json.loads((d / "run.json").read_text()) for d in backend.layout.records.iterdir()]
    assert len(summaries) == 2
    for summary in summaries:
        assert summary["error_kind"] == "runtime_error"
        assert "DockerError" in summary["runtime_error"]
        assert summary["left_behind"] == str(backend.layout.runs / summary["run_id"])
        assert "DockerError" in summary["cleanup_errors"][0]
