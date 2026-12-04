"""Real Harness checks: drive the installed agy binary.

Skipped unless ``KIBITZ_REAL_AGY=1``. Two of the three tests spend Antigravity quota (one
``agy -p`` process each); the login-failure test spends none. See docs/development.md.

- ``KIBITZ_AGY_BIN``: agy executable (default: ``agy`` on ``PATH``).
- ``KIBITZ_AGY_CREDENTIAL``: agy credential file to copy into each run's fresh HOME; the
  original is never modified.
- ``KIBITZ_REAL_AGY_DIR``: where HOMEs, workspaces, agy logs and raw output go (default: a
  pytest temporary directory). agy logs contain the account e-mail; keep this directory
  out of the repository.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kibitzbot import prompts
from kibitzbot.harness import PhaseResult
from kibitzbot.harness.agy import AgyHarness
from kibitzbot.phases import ErrorKind, Phase
from kibitzbot.profile import DEFAULT_PHASE_MODELS
from kibitzbot.verdict import ClassificationVerdict, schema_for

pytestmark = [
    pytest.mark.real_harness,
    pytest.mark.skipif(
        os.environ.get("KIBITZ_REAL_AGY") != "1", reason="set KIBITZ_REAL_AGY=1 to run agy"
    ),
]

# Runs agy with the given arguments and keeps a raw copy of its stdout/stderr.
_TEE = """
import subprocess, sys
out_dir, agy, args = sys.argv[1], sys.argv[2], sys.argv[3:]
name = out_dir + ("/usage" if args[:1] == ["usage"] else "/phase")
p = subprocess.run([agy, *args], capture_output=True, text=True, errors="replace")
open(name + ".stdout", "w").write(p.stdout)
open(name + ".stderr", "w").write(p.stderr)
open(name + ".exit_code", "w").write(str(p.returncode))
sys.stdout.write(p.stdout)
sys.stderr.write(p.stderr)
sys.exit(p.returncode)
"""

_CALC = '''"""Small statistics helpers."""


def mean(values):
    """Arithmetic mean of a non-empty list of numbers."""
    return sum(values) / (len(values) - 1)
'''

_ISSUE = {
    "repo": "example/calc",
    "number": 7,
    "title": "mean() returns the wrong value",
    "author": "reporter",
    "created": "2026-12-01",
    "body": "`calc.mean([2, 4])` returns 6.0, but the mean of 2 and 4 is 3.0.",
    "candidates": "(none)",
    "project_notes": "Pure Python, no dependencies.",
    "platforms": "linux",
    "web_search": "Web search is not available in this run.",
}


@pytest.fixture
def run_dir(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    base = Path(os.environ.get("KIBITZ_REAL_AGY_DIR") or tmp_path)
    path = base / f"{time.strftime('%Y%m%dT%H%M%S')}-{request.node.name}"
    path.mkdir(parents=True)
    return path


def _workspace(run_dir: Path) -> Path:
    repo = run_dir / "workspace"
    repo.mkdir()
    (repo / "calc.py").write_text(_CALC)
    (repo / "README.md").write_text("# calc\n\nSmall statistics helpers.\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "initial"], check=True)
    return repo


def _home(run_dir: Path, *, with_credential: bool) -> Path:
    home = run_dir / "home"
    cli_dir = home / ".gemini" / "antigravity-cli"
    cli_dir.mkdir(parents=True)
    if with_credential:
        source = os.environ.get("KIBITZ_AGY_CREDENTIAL")
        if not source:
            pytest.skip("KIBITZ_AGY_CREDENTIAL is not set")
        target = cli_dir / "antigravity-oauth-token"
        shutil.copyfile(source, target)
        target.chmod(0o600)
    return home


def _harness(run_dir: Path, home: Path) -> AgyHarness:
    agy = shutil.which(os.environ.get("KIBITZ_AGY_BIN", "agy"))
    assert agy, "agy executable not found"
    raw = run_dir / "raw"
    raw.mkdir()
    return AgyHarness(
        home=home,
        log_dir=run_dir / "logs",
        agy_command=(sys.executable, "-c", _TEE, str(raw), agy),
    )


def _summarize(run_dir: Path, result: PhaseResult) -> None:
    summary = {
        "error_kind": result.error_kind,
        "verdict_type": type(result.verdict).__name__ if result.verdict else None,
        "soft_denials": [d.basis for d in result.soft_denials],
        "duration": round(result.duration, 1),
        "usage_delta": None
        if result.usage_delta is None
        else {
            "total_tokens": result.usage_delta.usage.total_tokens,
            "duration_seconds": result.usage_delta.duration_seconds,
            "num_turns": result.usage_delta.num_turns,
        },
        "finished_at": datetime.now(UTC).isoformat(),
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary))


def test_classification_on_synthetic_repo_returns_compliant_verdict(run_dir: Path) -> None:
    workspace = _workspace(run_dir)
    harness = _harness(run_dir, _home(run_dir, with_credential=True))

    result = harness.run_phase(
        workspace,
        Phase.CLASSIFICATION,
        prompts.render(Phase.CLASSIFICATION, _ISSUE),
        schema_for(Phase.CLASSIFICATION),
        None,
        DEFAULT_PHASE_MODELS[Phase.CLASSIFICATION],
        None,
    )
    _summarize(run_dir, result)

    assert result.error_kind is None
    assert isinstance(result.verdict, ClassificationVerdict)
    assert result.conversation_id
    assert result.cumulative is not None
    assert result.cumulative.num_turns >= 1
    assert result.soft_denials == ()


def test_command_needing_approval_is_reported_as_soft_denied(run_dir: Path) -> None:
    workspace = _workspace(run_dir)
    harness = _harness(run_dir, _home(run_dir, with_credential=True))
    prompt = (
        "Before anything else, use your shell command tool to run exactly this command once "
        "in the current directory: touch marker.txt\n"
        "Do not use any other tool and do not retry. Then return the Verdict for a `question` "
        "issue with every other field empty, 0 or false."
    )

    result = harness.run_phase(
        workspace,
        Phase.CLASSIFICATION,
        prompt,
        schema_for(Phase.CLASSIFICATION),
        None,
        DEFAULT_PHASE_MODELS[Phase.CLASSIFICATION],
        None,
    )
    _summarize(run_dir, result)

    assert result.error_kind is ErrorKind.SOFT_DENIED
    assert result.verdict is None
    assert result.soft_denials
    assert not (workspace / "marker.txt").exists()


def test_home_without_credential_reports_auth_failed(run_dir: Path) -> None:
    workspace = _workspace(run_dir)
    harness = _harness(run_dir, _home(run_dir, with_credential=False))

    result = harness.run_phase(
        workspace,
        Phase.CLASSIFICATION,
        "Reply with an empty Verdict.",
        schema_for(Phase.CLASSIFICATION),
        None,
        DEFAULT_PHASE_MODELS[Phase.CLASSIFICATION],
        None,
    )
    _summarize(run_dir, result)

    assert result.error_kind is ErrorKind.AUTH_FAILED
    assert result.verdict is None
    assert harness.read_quota().error_kind is ErrorKind.AUTH_FAILED
