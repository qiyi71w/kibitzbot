"""Profile YAML loading and fail-closed validation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from conftest import TARGET, Env, profile_yaml
from kibitzbot.phases import Phase
from kibitzbot.profile import Platform, WriteStage
from kibitzbot.profiles import (
    ProfileError,
    load_profile,
    load_profiles,
    missing_labels,
    parse_profile,
)
from kibitzbot.testing.fake_github import DEFAULT_LABELS
from kibitzbot.testing.webhooks import issue_opened

REPO_ROOT = Path(__file__).resolve().parents[1]


def valid() -> dict[str, Any]:
    return yaml.safe_load(profile_yaml("example/widgets"))


def test_valid_profile_loads() -> None:
    data = valid() | {"phase_models": {"classification": "model-x"}, "reply_language": "zh"}

    profile = parse_profile(data)

    assert profile.write_stage is WriteStage.SHADOW
    assert profile.reproduction_platforms == (Platform.LINUX,)
    assert profile.model_for(Phase.CLASSIFICATION) == "model-x"
    assert profile.label_for("proposal") is None


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"unexpected": 1}, "unknown field 'unexpected'"),
        ({"repo": "no-slash"}, "repo must be"),
        ({"reproduction_platforms": []}, "non-empty list"),
        ({"reproduction_platforms": ["beos"]}, "reproduction_platforms: 'beos'"),
        ({"write_stage": "everything"}, "write_stage: 'everything'"),
        ({"pr_review": True}, "pr_review must be false"),
        ({"triage_maintainer_issues": "yes"}, "triage_maintainer_issues"),
        ({"phase_models": {"triage": "m"}}, "phase_models: 'triage'"),
        ({"label_map": {"bug": "bug"}}, "'duplicate' must be mapped"),
        ({"label_map": {**valid()["label_map"], "feature": "x"}}, "unknown key 'feature'"),
        ({"label_map": {**valid()["label_map"], "bug": ""}}, "'bug' must name a label"),
    ],
)
def test_invalid_profiles_are_rejected(change: dict[str, Any], problem: str) -> None:
    with pytest.raises(ProfileError) as excinfo:
        parse_profile(valid() | change)
    assert any(problem in p for p in excinfo.value.problems), excinfo.value.problems


def test_missing_required_field_is_rejected() -> None:
    data = valid()
    del data["write_stage"]
    with pytest.raises(ProfileError, match="missing field 'write_stage'"):
        parse_profile(data)


@pytest.mark.parametrize("stage", ["labels", "comments", "close-duplicates"])
def test_profile_at_a_removed_write_stage_is_not_loaded(tmp_path: Path, stage: str) -> None:
    (tmp_path / "old.yaml").write_text(profile_yaml("example/old", stage=stage))

    loaded = load_profiles(tmp_path)

    assert dict(loaded.profiles) == {}
    assert [error.problems for error in loaded.errors] == [
        [f"write_stage: {stage!r} is not one of shadow, publish"]
    ]


def test_broken_and_duplicate_profiles_are_not_loaded(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text(profile_yaml("example/one"))
    (tmp_path / "b.yaml").write_text(profile_yaml("example/one"))
    (tmp_path / "c.yaml").write_text("repo: [unclosed\n")

    loaded = load_profiles(tmp_path)

    assert dict(loaded.profiles) == {}
    assert len(loaded.errors) == 2


@pytest.mark.parametrize("value", ["false", "[]", "0", "null", "''", "classification"])
def test_phase_models_given_as_anything_but_a_mapping_is_rejected(
    tmp_path: Path, value: str
) -> None:
    (tmp_path / "omitted.yaml").write_text(profile_yaml("example/omitted"))
    (tmp_path / "empty.yaml").write_text(profile_yaml("example/empty", extra="phase_models: {}\n"))
    (tmp_path / "bad.yaml").write_text(
        profile_yaml("example/bad", extra=f"phase_models: {value}\n")
    )

    loaded = load_profiles(tmp_path)

    assert sorted(loaded.profiles) == ["example/empty", "example/omitted"]
    assert [error.problems for error in loaded.errors] == [["phase_models must be a mapping"]]


def test_sandbox_profile_is_valid_shadow_and_uses_default_labels() -> None:
    profile = load_profile(REPO_ROOT / "profiles/qiyi71w/kibitzbot-sandbox.yaml")

    assert profile.repo == "qiyi71w/kibitzbot-sandbox"
    assert profile.write_stage is WriteStage.SHADOW
    assert missing_labels(profile, DEFAULT_LABELS) == []


def test_committed_profiles_all_load() -> None:
    directory = REPO_ROOT / "profiles"
    declared = sorted(
        yaml.safe_load(path.read_text(encoding="utf-8"))["repo"].casefold()
        for path in directory.rglob("*.yaml")
    )

    loaded = load_profiles(directory)

    assert loaded.errors == ()
    assert sorted(loaded.profiles) == declared
    readboard = loaded.profiles["qiyi71w/readboard"]
    assert not readboard.has_executable_platform
    recorded = json.loads((REPO_ROOT / "tests/fixtures/github/readboard.json").read_text())
    assert missing_labels(readboard, [label["name"] for label in recorded["labels"]]) == []


def test_missing_labels_pause_the_project(env: Env) -> None:
    env.github.repos[TARGET.casefold()].labels.remove("needs-info")
    env.start([])
    env.github.add_issue(TARGET, 1, title="t", body="b", author="reporter")
    env.deliver("issues", issue_opened(TARGET, 1, "reporter"), delivery_id="paused-1")
    env.step()

    assert env.state(TARGET, 1) is None
    assert env.runner.calls == []
    assert env.github.writes == []
    outcome = env.store.event_outcome("paused-1") or ""
    assert "labels missing from repository: needs-info" in outcome
