"""AgyHarness against the Harness fake replaying recorded agy runs (tests/fixtures/agy)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from kibitzbot.harness import PhaseResult, SessionUsage, SoftDenialBasis, TokenUsage
from kibitzbot.harness.agy import AgyHarness, read_log
from kibitzbot.phases import ErrorKind, Phase
from kibitzbot.testing.fake_agy import fake_agy_command
from kibitzbot.verdict import ClassificationVerdict, Primary, schema_for

RECORDINGS = Path(__file__).parent / "fixtures" / "agy"
CLASSIFICATION_SCHEMA = schema_for(Phase.CLASSIFICATION)


def harness(tmp_path: Path, recording: str, **options: Any) -> AgyHarness:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return AgyHarness(
        home=home,
        log_dir=tmp_path / "logs",
        agy_command=fake_agy_command(RECORDINGS / recording, tmp_path / "invocation.json"),
        **options,
    )


def run(
    tmp_path: Path,
    recording: str,
    *,
    schema: Mapping[str, Any] = CLASSIFICATION_SCHEMA,
    conversation_id: str | None = None,
    model: str | None = None,
    prev_cumulative: SessionUsage | None = None,
    **options: Any,
) -> PhaseResult:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return harness(tmp_path, recording, **options).run_phase(
        workspace,
        Phase.CLASSIFICATION,
        "Classify the issue.",
        schema,
        conversation_id,
        model,
        prev_cumulative,
    )


def invocation(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "invocation.json").read_text())


def test_success_returns_verdict_from_structured_output(tmp_path: Path) -> None:
    result = run(tmp_path, "classification-success")

    assert result.error_kind is None
    assert isinstance(result.verdict, ClassificationVerdict)
    assert result.verdict.primary is Primary.BUG
    assert result.conversation_id == "00000000-0000-4000-8000-000000000101"
    assert result.soft_denials == ()


@pytest.mark.parametrize(
    ("recording", "basis"),
    [
        ("soft-deny-stderr-only", SoftDenialBasis.STDERR_AUTO_DENIED),
        ("soft-deny-log-only", SoftDenialBasis.LOG_SOFT_DENY),
        ("soft-deny-tool-error-only", SoftDenialBasis.TOOL_PERMISSION_ERROR),
        ("soft-deny-command-without-output-only", SoftDenialBasis.COMMAND_WITHOUT_OUTPUT),
        ("soft-deny-mcp-exec-without-output-only", SoftDenialBasis.COMMAND_WITHOUT_OUTPUT),
        ("soft-deny-subagent-step-only", SoftDenialBasis.SUBAGENT_STEP),
    ],
)
def test_each_soft_denial_basis_voids_the_verdict(
    tmp_path: Path, recording: str, basis: SoftDenialBasis
) -> None:
    result = run(tmp_path, recording)

    assert result.error_kind is ErrorKind.SOFT_DENIED
    assert result.verdict is None
    assert {d.basis for d in result.soft_denials} == {basis}


@pytest.mark.parametrize("web_search", [False, True])
def test_a_subagent_step_voids_the_verdict_in_any_run(tmp_path: Path, web_search: bool) -> None:
    result = run(tmp_path, "soft-deny-subagent-step-only", web_search=web_search)

    assert result.error_kind is ErrorKind.SOFT_DENIED
    assert {(d.basis, d.step_index) for d in result.soft_denials} == {
        (SoftDenialBasis.SUBAGENT_STEP, 100)
    }


def test_web_search_voids_the_verdict_when_the_tool_set_excludes_it(tmp_path: Path) -> None:
    result = run(tmp_path, "search-web-step", web_search=False)

    assert result.error_kind is ErrorKind.SOFT_DENIED
    assert result.verdict is None
    assert [(d.basis, d.tool_name) for d in result.soft_denials] == [
        (SoftDenialBasis.WEB_SEARCH_NOT_ALLOWED, "search_web")
    ]


def test_web_search_in_a_run_whose_tool_set_includes_it_keeps_the_verdict(
    tmp_path: Path,
) -> None:
    result = run(tmp_path, "search-web-step", web_search=True)

    assert result.error_kind is None
    assert isinstance(result.verdict, ClassificationVerdict)
    assert result.soft_denials == ()


def test_custom_main_agent_is_selected_with_agent_argument(tmp_path: Path) -> None:
    run(tmp_path, "classification-success", agent="kibitz-run1")

    argv = invocation(tmp_path)["argv"]
    assert argv[argv.index("--agent") + 1] == "kibitz-run1"


@pytest.mark.parametrize(
    ("recording", "bases"),
    [
        (
            "soft-deny-default-mode",
            {
                SoftDenialBasis.STDERR_AUTO_DENIED,
                SoftDenialBasis.LOG_SOFT_DENY,
                SoftDenialBasis.COMMAND_WITHOUT_OUTPUT,
            },
        ),
        (
            "soft-deny-sandbox-escape",
            {
                SoftDenialBasis.STDERR_AUTO_DENIED,
                SoftDenialBasis.LOG_SOFT_DENY,
                SoftDenialBasis.TOOL_PERMISSION_ERROR,
            },
        ),
    ],
)
def test_recorded_soft_denials_report_every_basis_present(
    tmp_path: Path, recording: str, bases: set[SoftDenialBasis]
) -> None:
    result = run(tmp_path, recording)

    assert result.error_kind is ErrorKind.SOFT_DENIED
    assert {d.basis for d in result.soft_denials} == bases


@pytest.mark.parametrize(
    "recording",
    [
        # Plain JSON envelope: "Error: authentication required. Run 'agy' to log in…"
        "auth-required-print",
        # stream-json: "Authentication required. Please visit the URL…", then a 60 s wait.
        "auth-required-stream-json",
    ],
)
def test_print_without_login_reports_auth_failed(tmp_path: Path, recording: str) -> None:
    result = run(tmp_path, recording)

    assert result.error_kind is ErrorKind.AUTH_FAILED
    assert result.verdict is None
    assert result.cumulative is None


def test_login_text_in_a_tool_result_does_not_make_another_failure_a_login_failure(
    tmp_path: Path,
) -> None:
    # A command's output says "Authentication required"; agy then exits 1 for another reason.
    result = run(tmp_path, "auth-text-in-tool-output")

    assert result.error_kind is ErrorKind.HARNESS_ERROR


def test_quota_read_without_login_reports_auth_failed(tmp_path: Path) -> None:
    reading = harness(tmp_path, "auth-sign-in-usage").read_quota()

    assert reading.error_kind is ErrorKind.AUTH_FAILED
    assert reading.buckets == ()


def test_quota_read_returns_every_pool(tmp_path: Path) -> None:
    reading = harness(tmp_path, "usage-json").read_quota()

    assert reading.error_kind is None
    assert [b.id for b in reading.buckets] == ["gemini-weekly", "gemini-5h", "3p-weekly", "3p-5h"]
    assert all(0 <= b.remaining_fraction <= 1 for b in reading.buckets)


def test_output_not_matching_the_schema_is_schema_invalid(tmp_path: Path) -> None:
    # Recorded with the prototype Classification schema, which lacks fields v1 requires.
    result = run(tmp_path, "prototype-schema-classification")

    assert result.error_kind is ErrorKind.SCHEMA_INVALID
    assert result.verdict is None
    assert result.cumulative is not None


def test_phase_usage_is_the_difference_from_the_previous_cumulative(tmp_path: Path) -> None:
    first = run(tmp_path / "a", "v4-classification")
    second = run(
        tmp_path / "b",
        "v4-reproduction-resumed",
        conversation_id=first.conversation_id,
        prev_cumulative=first.cumulative,
    )

    assert first.usage_delta == first.cumulative
    assert second.conversation_id == first.conversation_id
    assert second.usage_delta is not None
    assert second.usage_delta.usage == TokenUsage(
        input_tokens=172614 - 62914,
        output_tokens=17912 - 7693,
        thinking_tokens=7681 - 4484,
        cache_read_tokens=1654801 - 468868,
        total_tokens=190526 - 70607,
    )
    assert second.usage_delta.duration_seconds == pytest.approx(304.254954957 - 94.672856673)
    assert second.usage_delta.num_turns == 1


def test_agy_runs_pinned_to_default_mode_and_resumes_the_conversation(tmp_path: Path) -> None:
    run(
        tmp_path,
        "classification-success",
        conversation_id="conv-1",
        model="gemini-4-hydrogen-medium",
        settings={"agentMode": "auto", "permissions": {"deny": ["command(*)"]}},
    )

    argv = invocation(tmp_path)["argv"]
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings == {"agentMode": "", "permissions": {"deny": ["command(*)"]}}
    assert argv[argv.index("--conversation") + 1] == "conv-1"
    assert argv[argv.index("--model") + 1] == "gemini-4-hydrogen-medium"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert json.loads(argv[argv.index("--json-schema") + 1]) == CLASSIFICATION_SCHEMA
    assert argv[argv.index("--print-timeout") + 1] == "900s"
    assert "--input-format" not in argv
    assert "--dangerously-skip-permissions" not in argv


def test_first_phase_starts_a_new_conversation_with_the_account_model(tmp_path: Path) -> None:
    run(tmp_path, "classification-success")

    argv = invocation(tmp_path)["argv"]
    assert "--conversation" not in argv
    assert "--model" not in argv


def test_agy_gets_only_a_secret_free_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghp_should_not_leak")
    monkeypatch.setenv("KIBITZ_WEBHOOK_SECRET", "should-not-leak")

    run(tmp_path, "classification-success")

    env = invocation(tmp_path)["env"]
    assert env["HOME"] == str(tmp_path / "home")
    assert set(env) <= {"PATH", "HOME", "LANG", "TERM", "LC_CTYPE"}


def test_process_outliving_its_print_timeout_is_a_timeout(tmp_path: Path) -> None:
    result = run(
        tmp_path,
        "hangs",
        print_timeouts={Phase.CLASSIFICATION: 0.2},
        kill_grace=0.5,
    )

    assert result.error_kind is ErrorKind.TIMEOUT
    assert result.verdict is None
    assert result.duration < 5


def test_a_log_the_harness_container_replaced_is_not_followed(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_bytes(b"private key")
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.log").write_bytes(b"agy log line\n")
    (out / "link.log").symlink_to(secret)
    os.mkfifo(out / "fifo.log")

    assert read_log(out / "a.log") == b"agy log line\n"
    assert read_log(out / "link.log") == b""
    assert read_log(out / "fifo.log") == b""
    assert read_log(out / "missing.log") == b""
