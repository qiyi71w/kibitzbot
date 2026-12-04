"""Project profile data model (ADR 0005).

Only the model lives here. Loading YAML and fail-closed validation against the target
repository are separate concerns.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from kibitzbot.phases import Phase
from kibitzbot.verdict import Primary


class Platform(StrEnum):
    LINUX = "linux"
    WINDOWS = "windows"
    MACOS = "macos"


EXECUTABLE_PLATFORMS = frozenset({Platform.LINUX})
"""Platforms v1 can run commands on; the others only inform the comment."""


class WriteStage(StrEnum):
    """GitHub write stages, lowest first. Compare with ``rank``, not string order."""

    SHADOW = "shadow"
    LABELS = "labels"
    COMMENTS = "comments"
    CLOSE_DUPLICATES = "close-duplicates"

    @property
    def rank(self) -> int:
        return _STAGE_ORDER.index(self)


_STAGE_ORDER = tuple(WriteStage)


def effective_stage(profile_stage: WriteStage, override: WriteStage | None) -> WriteStage:
    """The stage writes run at: the lower of the profile's stage and the runtime override.

    The override (``kibitz project stage``) can only lower the stage; an override above
    the profile's stage leaves the profile's stage in effect.
    """
    if override is None:
        return profile_stage
    return min(profile_stage, override, key=lambda stage: stage.rank)


NEEDS_INFO = "needs-info"
"""Label-map key for the needs-info state, next to the eight Classification primaries."""

LABEL_MAP_KEYS = frozenset({*(p.value for p in Primary), NEEDS_INFO})

DEFAULT_PHASE_MODELS: Mapping[Phase, str | None] = {
    Phase.CLASSIFICATION: "gemini-4-hydrogen-medium",
    Phase.REPRODUCTION: None,
    Phase.FOLLOW_UP: None,
}
"""Initial per-phase models; ``None`` keeps the Harness account's default model."""


@dataclass(frozen=True, slots=True)
class ProjectProfile:
    """Settings for one onboarded repository.

    ``label_map`` maps each key in ``LABEL_MAP_KEYS`` to an existing repository label, or
    to ``None`` when that Classification/state is not labelled. ``phase_models`` overrides
    ``DEFAULT_PHASE_MODELS`` per phase.
    """

    repo: str
    exec_image: str
    reproduction_platforms: tuple[Platform, ...]
    label_map: Mapping[str, str | None]
    write_stage: WriteStage
    reply_language: str | None = None
    triage_maintainer_issues: bool = False
    phase_models: Mapping[Phase, str] = field(default_factory=dict)
    build_hints: str = ""
    pr_review: bool = False

    @property
    def has_executable_platform(self) -> bool:
        return any(p in EXECUTABLE_PLATFORMS for p in self.reproduction_platforms)

    def model_for(self, phase: Phase) -> str | None:
        return self.phase_models.get(phase, DEFAULT_PHASE_MODELS[phase])

    def label_for(self, key: str) -> str | None:
        return self.label_map.get(key)
