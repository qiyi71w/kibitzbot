"""Onboarding: ``profile draft`` over recorded repository metadata, and ``profile validate``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from conftest import DESKTOP, TARGET, Env, profile_yaml, write_config
from kibitzbot.cli import main
from kibitzbot.onboarding import parse_workflow
from kibitzbot.profiles import ProfileError, load_profile, parse_profile
from kibitzbot.testing.fake_github import FakeGitHub, serve_http

RECORDED = Path(__file__).parent / "fixtures/github/readboard.json"
"""qiyi71w/readboard as `profile draft` read it through the App (see the README beside it)."""
READBOARD = "qiyi71w/readboard"


def add_recorded(github: FakeGitHub, *, installation_id: int | None, public: bool) -> dict:
    data = json.loads(RECORDED.read_text(encoding="utf-8"))
    repo = github.add_repo(
        data["repo"],
        installation_id,
        labels=tuple(label["name"] for label in data["labels"]),
        head_sha=data["commit"],
        public=public,
    )
    repo.files = data["files"]
    repo.languages = data["languages"]
    repo.label_descriptions = {la["name"]: la["description"] for la in data["labels"]}
    repo.fork_of = data["fork_of"]
    return data


def draft(env: Env, url: str, out: Path, *, public_read_installation: int | None = None) -> int:
    config = write_config(env, url, public_read_installation=public_read_installation)
    return main(
        ["--config", str(config), "profile", "draft", READBOARD, "--profiles-dir", str(out)]
    )


def test_draft_from_recorded_metadata_through_the_app(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded = add_recorded(env.github, installation_id=7, public=False)
    out = env.tmp / "drafts"
    with serve_http(env.github) as url:
        assert draft(env, url, out) == 0

    assert "through the kibitzbot App's installation token" in capsys.readouterr().out
    assert env.github.writes == []

    # Settled defaults are written; pending decisions are left out, so the draft fails closed.
    profile_path = out / "qiyi71w" / "readboard.yaml"
    data = yaml.safe_load(profile_path.read_text())
    assert data["write_stage"] == "shadow"
    assert data["pr_review"] is False
    assert data["triage_maintainer_issues"] is False
    assert data["exec_image"] == "readboard"
    with pytest.raises(ProfileError) as missing:
        load_profile(profile_path)
    assert missing.value.problems == ["missing field 'reproduction_platforms'"]
    with pytest.raises(ProfileError) as unmapped:
        parse_profile(data | {"reproduction_platforms": ["windows"]})
    assert len(unmapped.value.problems) == 9
    assert all("must be mapped to a label or to null" in p for p in unmapped.value.problems)

    report = (out / "qiyi71w" / "readboard.facts.md").read_text()
    assert f"at commit `{recorded['commit']}`" in report
    assert "Repository: private, fork of yzyray/readboard." in report
    for row in (
        "| `ubuntu-latest` | linux |",
        "| `windows-2022` | windows | ci.yml: verify_run;",
        "| `windows-latest` | windows | package-release.yml: package |",
    ):
        assert row in report
    assert (
        "run (pwsh): dotnet test tests/Readboard.VerificationTests/"
        "Readboard.VerificationTests.csproj --no-restore"
    ) in report
    assert "uses actions/setup-dotnet@v4 (dotnet-version=10.0.104)" in report
    assert "- .NET solution: `readboard.sln`" in report
    assert "- npm: `package.json`" in report
    assert "- AGENTS.md: none" in report
    assert "- CONTRIBUTING: none" in report
    assert "| `.github/ISSUE_TEMPLATE/bug_report.yml` | bug |" in report
    assert f"## Labels ({len(recorded['labels'])})" in report
    for label in recorded["labels"]:
        assert f"| `{label['name']}` |" in report

    dockerfile = (out / "images" / "readboard" / "Dockerfile").read_text()
    assert "FROM debian:trixie-slim" in dockerfile
    note = " ".join(dockerfile.replace("\n# ", " ").split())
    assert (
        "add the toolchain the project builds with (build manifests: .NET project, .NET SDK, "
        ".NET solution, npm; CI setup steps: actions/setup-dotnet@v4 (dotnet-version=10.0.104)"
    ) in note


def test_draft_reads_a_public_repository_through_the_public_read_installation_deterministically(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    add_recorded(env.github, installation_id=None, public=True)
    first, second = env.tmp / "first", env.tmp / "second"
    with serve_http(env.github) as url:
        # Without a public-read installation a repository without the App is not read.
        assert draft(env, url, first) == 1
        assert "public_read_installation" in capsys.readouterr().err
        assert not first.exists()
        assert draft(env, url, first, public_read_installation=1) == 0
        assert draft(env, url, second, public_read_installation=1) == 0
        profile = first / "qiyi71w" / "readboard.yaml"
        profile.write_text("edited\n")
        assert draft(env, url, first, public_read_installation=1) == 1

    assert "already exists" in capsys.readouterr().err
    assert profile.read_text() == "edited\n"
    files = ("qiyi71w/readboard.facts.md", "images/readboard/Dockerfile")
    for name in files:
        assert (first / name).read_bytes() == (second / name).read_bytes()
    report = (second / "qiyi71w/readboard.facts.md").read_text()
    assert "through the token of App installation 1 (public data, read-only)" in report
    assert "Repository: public, fork of yzyray/readboard." in report


def test_workflow_runners_expand_matrices_and_bad_files_are_reported() -> None:
    workflow = parse_workflow(
        ".github/workflows/test.yml",
        """\
on: [push, pull_request]
jobs:
  test:
    strategy:
      matrix:
        os: [ubuntu-22.04, windows-2022]
        include:
          - os: macos-14
    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/setup-java@v4
        with: {distribution: temurin, java-version: 21}
      - run: mvn -B test
  release:
    uses: ./.github/workflows/release.yml
""",
    )

    assert workflow.triggers == ("push", "pull_request")
    test, release = workflow.jobs
    assert test.runners == ("ubuntu-22.04", "windows-2022", "macos-14")
    assert test.steps == (
        "uses actions/setup-java@v4 (distribution=temurin, java-version=21)",
        "run: mvn -B test",
    )
    assert release.runners == ()
    assert release.steps == ("uses ./.github/workflows/release.yml",)
    assert parse_workflow("x.yml", "jobs: [unclosed").error is not None


def test_validate_rejects_missing_fields_unknown_labels_and_pr_review(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    public = env.github.add_repo("example/public-lib", None, public=True)
    (env.profiles / "public-lib.yaml").write_text(profile_yaml("example/public-lib"))
    public.labels.append("needs-info")
    with serve_http(env.github) as url:
        assert main(["--config", str(write_config(env, url)), "profile", "validate"]) == 1
        assert "rejected: example/public-lib: cannot read its labels" in capsys.readouterr().out
        config = str(write_config(env, url, public_read_installation=1))
        assert main(["--config", config, "profile", "validate"]) == 0
        ok = capsys.readouterr().out

        (env.profiles / "desktop.yaml").write_text(
            profile_yaml(DESKTOP).replace("bug: bug", "bug: kind/bug")
        )
        (env.profiles / "no-stage.yaml").write_text(
            profile_yaml("example/no-stage").replace("write_stage: shadow\n", "")
        )
        (env.profiles / "old-stage.yaml").write_text(
            profile_yaml("example/old-stage", stage="comments")
        )
        (env.profiles / "pr.yaml").write_text(profile_yaml("example/pr", extra="pr_review: true\n"))
        assert main(["--config", config, "profile", "validate"]) == 1
        rejected = capsys.readouterr().out

    assert f"ok: {TARGET}: labels checked through the kibitzbot App's installation token" in ok
    assert (
        "ok: example/public-lib: labels checked through the token of App installation 1 "
        "(public data, read-only)"
    ) in ok
    assert "Exec image python:3.12-slim used as is" in ok
    assert f"rejected: {DESKTOP}: labels missing from repository: kind/bug" in rejected
    assert "no-stage.yaml: missing field 'write_stage'" in rejected
    assert "old-stage.yaml: write_stage: 'comments' is not one of shadow, publish" in rejected
    assert "pr.yaml: pr_review must be false in v1" in rejected
    assert f"ok: {TARGET}" in rejected
    assert env.github.writes == []
