"""Project profile YAML loading and fail-closed validation.

``parse_profile`` checks a profile's shape and values without network access;
``missing_labels`` checks its label map against the labels the repository actually has.
A profile that fails either check pauses its project: no event of that repository is
acted on until the profile is fixed. ``profile validate`` reuses both checks.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from kibitzbot.phases import Phase
from kibitzbot.profile import LABEL_MAP_KEYS, Platform, ProjectProfile, WriteStage

_REPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")

_REQUIRED = ("repo", "exec_image", "reproduction_platforms", "label_map", "write_stage")
_OPTIONAL = (
    "reply_language",
    "triage_maintainer_issues",
    "phase_models",
    "build_hints",
    "pr_review",
)


class ProfileError(ValueError):
    """A profile that must not be used; ``problems`` lists every reason found."""

    def __init__(self, source: str, problems: list[str]) -> None:
        super().__init__(f"{source}: " + "; ".join(problems))
        self.source = source
        self.problems = problems


def load_profile(path: Path) -> ProjectProfile:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ProfileError(str(path), [f"cannot read YAML: {exc}"]) from exc
    return parse_profile(data, source=str(path))


def parse_profile(data: object, *, source: str = "<profile>") -> ProjectProfile:
    """Build a profile from parsed YAML, rejecting anything unknown, missing or ill-typed."""
    if not isinstance(data, Mapping):
        raise ProfileError(source, ["top level must be a mapping"])
    problems: list[str] = []
    unknown = sorted(set(map(str, data)) - {*_REQUIRED, *_OPTIONAL})
    problems += [f"unknown field {key!r}" for key in unknown]
    problems += [f"missing field {key!r}" for key in _REQUIRED if key not in data]
    if problems:
        raise ProfileError(source, problems)

    repo = data["repo"]
    if not isinstance(repo, str) or not _REPO.match(repo):
        problems.append("repo must be 'owner/name'")
    exec_image = data["exec_image"]
    if not isinstance(exec_image, str) or not exec_image:
        problems.append("exec_image must be a non-empty string")
    platforms = _platforms(data["reproduction_platforms"], problems)
    label_map = _label_map(data["label_map"], problems)
    write_stage = _enum(WriteStage, data["write_stage"], "write_stage", problems)
    reply_language = data.get("reply_language")
    if reply_language is not None and (not isinstance(reply_language, str) or not reply_language):
        problems.append("reply_language must be a non-empty string or null")
    triage_maintainer = data.get("triage_maintainer_issues", False)
    if not isinstance(triage_maintainer, bool):
        problems.append("triage_maintainer_issues must be true or false")
    phase_models = _phase_models(data.get("phase_models", {}), problems)
    build_hints = data.get("build_hints", "")
    if not isinstance(build_hints, str):
        problems.append("build_hints must be a string")
    if data.get("pr_review", False) is not False:
        problems.append("pr_review must be false in v1")
    if problems:
        raise ProfileError(source, problems)
    return ProjectProfile(
        repo=repo,
        exec_image=exec_image,
        reproduction_platforms=platforms,
        label_map=label_map,
        write_stage=write_stage,
        reply_language=reply_language,
        triage_maintainer_issues=triage_maintainer,
        phase_models=phase_models,
        build_hints=build_hints,
        pr_review=False,
    )


def missing_labels(profile: ProjectProfile, repo_labels: Iterable[str]) -> list[str]:
    """Mapped labels the repository does not have (GitHub label names ignore case)."""
    existing = {label.casefold() for label in repo_labels}
    return sorted(
        {
            label
            for label in profile.label_map.values()
            if label is not None and label.casefold() not in existing
        }
    )


@dataclass(frozen=True, slots=True)
class ProfileSet:
    """Every profile in a directory, the file each came from, plus the files that failed to
    load."""

    profiles: Mapping[str, ProjectProfile]
    errors: tuple[ProfileError, ...]
    paths: Mapping[str, Path]


def load_profiles(directory: Path) -> ProfileSet:
    """Load ``*.yaml`` under ``directory``; a repository declared twice is rejected."""
    profiles: dict[str, ProjectProfile] = {}
    paths: dict[str, Path] = {}
    sources: dict[str, str] = {}
    errors: list[ProfileError] = []
    for path in sorted(directory.rglob("*.yaml")):
        try:
            profile = load_profile(path)
        except ProfileError as exc:
            errors.append(exc)
            continue
        key = profile.repo.casefold()
        if key in sources:
            errors.append(ProfileError(str(path), [f"repo also declared in {sources[key]}"]))
            profiles.pop(key, None)
            paths.pop(key, None)
            continue
        sources[key] = str(path)
        profiles[key] = profile
        paths[key] = path
    return ProfileSet(profiles, tuple(errors), paths)


def _platforms(value: Any, problems: list[str]) -> tuple[Platform, ...]:
    if not isinstance(value, list) or not value:
        problems.append("reproduction_platforms must be a non-empty list")
        return ()
    platforms = tuple(_enum(Platform, v, "reproduction_platforms", problems) for v in value)
    if len(set(platforms)) != len(platforms):
        problems.append("reproduction_platforms lists a platform twice")
    return platforms


def _label_map(value: Any, problems: list[str]) -> dict[str, str | None]:
    if not isinstance(value, Mapping):
        problems.append("label_map must be a mapping")
        return {}
    keys = set(map(str, value))
    problems += [f"label_map: unknown key {k!r}" for k in sorted(keys - LABEL_MAP_KEYS)]
    problems += [
        f"label_map: {k!r} must be mapped to a label or to null"
        for k in sorted(LABEL_MAP_KEYS - keys)
    ]
    for key, label in value.items():
        if label is not None and (not isinstance(label, str) or not label.strip()):
            problems.append(f"label_map: {key!r} must name a label or be null")
    return {str(k): v for k, v in value.items()}


def _phase_models(value: Any, problems: list[str]) -> dict[Phase, str]:
    if not isinstance(value, Mapping):
        problems.append("phase_models must be a mapping")
        return {}
    models: dict[Phase, str] = {}
    for key, model in value.items():
        phase = _enum(Phase, key, "phase_models", problems)
        if not isinstance(model, str) or not model:
            problems.append(f"phase_models: {key!r} must name a model")
        elif phase is not None:
            models[phase] = model
    return models


def _enum[E](kind: type[E], value: Any, field: str, problems: list[str]) -> E:
    try:
        return kind(value)  # type: ignore[call-arg]
    except ValueError:
        allowed = ", ".join(str(v) for v in kind)  # type: ignore[attr-defined]
        problems.append(f"{field}: {value!r} is not one of {allowed}")
        return None  # type: ignore[return-value]
