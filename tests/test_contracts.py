"""Shared contracts: run context rules and Verdict schema/model agreement."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

import pytest

from kibitzbot.context import RunContext, RunMode
from kibitzbot.phases import Phase
from kibitzbot.profile import Platform, ProjectProfile, WriteStage
from kibitzbot.testing.fake_runner import (
    classification_verdict,
    follow_up_verdict,
    reproduction_verdict,
)
from kibitzbot.verdict import (
    MAX_STRING,
    ClassificationChange,
    MaintainerStop,
    Primary,
    Priority,
    parse_verdict,
    schema_for,
    validation_errors,
)

SOURCE = Path("/pool/example")
AS_OF = datetime(2026, 1, 1, tzinfo=UTC)


def test_live_context_has_no_cutoff() -> None:
    assert RunContext.live("o/r", "abc", SOURCE).as_of is None
    with pytest.raises(ValueError, match="live"):
        RunContext(RunMode.LIVE, "o/r", "abc", AS_OF, SOURCE)


def test_replay_context_requires_an_aware_cutoff() -> None:
    assert RunContext.replay("o/r", "abc", AS_OF, SOURCE).as_of == AS_OF
    with pytest.raises(ValueError, match="as_of"):
        RunContext(RunMode.REPLAY, "o/r", "abc", None, SOURCE)
    with pytest.raises(ValueError, match="timezone"):
        RunContext.replay("o/r", "abc", datetime(2026, 1, 1), SOURCE)


def as_json(value: Any) -> Any:
    """A Verdict as the Harness would return it."""
    if dataclasses.is_dataclass(value):
        return {f.name: as_json(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, tuple):
        return [as_json(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    return value


@pytest.mark.parametrize(
    ("phase", "verdict"),
    [
        (Phase.CLASSIFICATION, classification_verdict()),
        (Phase.REPRODUCTION, reproduction_verdict()),
        (Phase.FOLLOW_UP, follow_up_verdict()),
        (
            Phase.FOLLOW_UP,
            follow_up_verdict(
                classification_change=ClassificationChange(Primary.WONTFIX, Priority.NONE, 0, ""),
                maintainer_stop=MaintainerStop.INTENDED_DESIGN,
                stop_source_comment_id=42,
                stop_quote="This is intended.",
            ),
        ),
    ],
)
def test_every_verdict_round_trips_through_its_schema(phase: Phase, verdict: Any) -> None:
    data = as_json(verdict)

    assert validation_errors(schema_for(phase), data) == []
    assert parse_verdict(phase, data) == verdict


def test_schema_rejects_a_missing_field_and_an_unknown_enum_value() -> None:
    data = as_json(classification_verdict())
    del data["static_findings"]
    assert validation_errors(schema_for(Phase.CLASSIFICATION), data)

    data = as_json(follow_up_verdict())
    data["maintainer_stop"] = "stop"
    assert validation_errors(schema_for(Phase.FOLLOW_UP), data)


@pytest.mark.parametrize(
    ("phase", "field", "value"),
    [
        (Phase.CLASSIFICATION, "explanation", "x"),
        (Phase.CLASSIFICATION, "code_refs", ["x"]),
        (Phase.REPRODUCTION, "static_findings", "x"),
        (Phase.REPRODUCTION, "missing_info", ["x"]),
        (Phase.FOLLOW_UP, "stop_quote", "x"),
    ],
)
def test_schema_bounds_the_length_of_strings_that_reach_a_comment(
    phase: Phase, field: str, value: str | list[str]
) -> None:
    verdicts = {
        Phase.CLASSIFICATION: classification_verdict,
        Phase.REPRODUCTION: reproduction_verdict,
        Phase.FOLLOW_UP: follow_up_verdict,
    }
    data = as_json(verdicts[phase]())

    def sized(length: int) -> str | list[str]:
        return "x" * length if isinstance(value, str) else ["x" * length]

    data[field] = sized(MAX_STRING)
    assert validation_errors(schema_for(phase), data) == []
    data[field] = sized(MAX_STRING + 1)
    assert validation_errors(schema_for(phase), data)


def test_profile_models_and_stages() -> None:
    profile = ProjectProfile(
        repo="o/r",
        exec_image="images/r/Dockerfile",
        reproduction_platforms=(Platform.WINDOWS,),
        label_map={},
        write_stage=WriteStage.LABELS,
        phase_models={Phase.REPRODUCTION: "custom-model"},
    )

    assert profile.model_for(Phase.CLASSIFICATION) == "gemini-4-hydrogen-medium"
    assert profile.model_for(Phase.REPRODUCTION) == "custom-model"
    assert profile.model_for(Phase.FOLLOW_UP) is None
    assert not profile.has_executable_platform
    assert WriteStage.CLOSE_DUPLICATES.rank > WriteStage.COMMENTS.rank
