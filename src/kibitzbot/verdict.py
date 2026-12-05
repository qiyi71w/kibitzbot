"""Verdict contracts: the structured result each phase hands back to the Orchestrator.

Every phase has one JSON Schema, passed to the Harness and used to validate its output, and
one frozen dataclass built from a validated object. Field meanings follow the spec's
"Verdict contract and reproduction audit" section.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import jsonschema

from kibitzbot.phases import Phase


class Primary(StrEnum):
    BUG = "bug"
    DOCUMENTATION = "documentation"
    ENHANCEMENT = "enhancement"
    PROPOSAL = "proposal"
    QUESTION = "question"
    WONTFIX = "wontfix"
    INVALID = "invalid"
    DUPLICATE = "duplicate"


class Priority(StrEnum):
    P0 = "p0"
    P1 = "p1"
    P2 = "p2"
    P3 = "p3"
    NONE = "none"


class ReproductionOutcome(StrEnum):
    REPRODUCED = "reproduced"
    NOT_REPRODUCED = "not_reproduced"
    PLATFORM_UNAVAILABLE = "platform_unavailable"
    NEEDS_INFO = "needs_info"


class MaintainerStop(StrEnum):
    NONE = "none"
    INTENDED_DESIGN = "intended_design"
    NOT_AN_ISSUE = "not_an_issue"


@dataclass(frozen=True, slots=True)
class ClassificationVerdict:
    primary: Primary
    rationale: str
    duplicate_of: int
    """Issue number of the original, ``0`` when not a duplicate."""
    fixed_in: str
    """PR or commit that already fixes the issue, ``""`` when none."""
    priority: Priority
    needs_reproduction: bool
    reproduction_plan: str
    reply_language: str
    code_refs: tuple[str, ...]
    explanation: str
    """Paragraph for the Reporter, written in ``reply_language``."""
    static_findings: str
    """What static analysis checked when reproduction is needed but the profile has no
    executable platform; ``""`` otherwise."""


@dataclass(frozen=True, slots=True)
class ReproductionCommand:
    command: str
    exit_code: int
    output_excerpt: str


@dataclass(frozen=True, slots=True)
class ReproductionVerdict:
    outcome: ReproductionOutcome
    summary: str
    observed: str
    expected: str
    commands: tuple[ReproductionCommand, ...]
    suspected_location: tuple[str, ...]
    unable_reason: str
    required_platform: str
    """Filled when ``outcome`` is ``platform_unavailable``."""
    static_findings: str
    missing_info: tuple[str, ...]
    """Filled when ``outcome`` is ``needs_info``."""
    explanation: str


@dataclass(frozen=True, slots=True)
class ClassificationChange:
    primary: Primary
    priority: Priority
    duplicate_of: int
    fixed_in: str


@dataclass(frozen=True, slots=True)
class FollowUpVerdict:
    reply_needed: bool
    explanation: str
    classification_change: ClassificationChange | None
    rerun_reproduction: bool
    maintainer_stop: MaintainerStop
    stop_source_comment_id: int
    """Comment carrying the stop signal, ``0`` when ``maintainer_stop`` is ``none``."""
    stop_quote: str
    """Verbatim excerpt of that comment expressing the stop."""
    recorded_context: tuple[str, ...]
    """Platform, version and similar facts the new comments supplied."""


Verdict = ClassificationVerdict | ReproductionVerdict | FollowUpVerdict


MAX_STRING = 20_000
"""``maxLength`` of every free-form Verdict string, list items included. Ten times the
2000 characters a comment section shows by default, and more than any field of a normal
Verdict needs (observed rationales and explanations run to a few hundred characters); it
bounds what a Verdict can hand to rendering and the Draft."""


def _str() -> dict[str, Any]:
    return {"type": "string", "maxLength": MAX_STRING}


def _int() -> dict[str, Any]:
    return {"type": "integer"}


def _bool() -> dict[str, Any]:
    return {"type": "boolean"}


def _strs() -> dict[str, Any]:
    return {"type": "array", "items": _str()}


def _enum(values: type[StrEnum]) -> dict[str, Any]:
    return {"type": "string", "enum": [v.value for v in values]}


def _object(properties: dict[str, Any], *, nullable: bool = False) -> dict[str, Any]:
    return {
        "type": ["object", "null"] if nullable else "object",
        "properties": properties,
        "required": list(properties),
    }


_CLASSIFICATION_SCHEMA = _object(
    {
        "primary": _enum(Primary),
        "rationale": _str(),
        "duplicate_of": _int(),
        "fixed_in": _str(),
        "priority": _enum(Priority),
        "needs_reproduction": _bool(),
        "reproduction_plan": _str(),
        "reply_language": _str(),
        "code_refs": _strs(),
        "explanation": _str(),
        "static_findings": _str(),
    }
)

_REPRODUCTION_SCHEMA = _object(
    {
        "outcome": _enum(ReproductionOutcome),
        "summary": _str(),
        "observed": _str(),
        "expected": _str(),
        "commands": {
            "type": "array",
            "items": _object({"command": _str(), "exit_code": _int(), "output_excerpt": _str()}),
        },
        "suspected_location": _strs(),
        "unable_reason": _str(),
        "required_platform": _str(),
        "static_findings": _str(),
        "missing_info": _strs(),
        "explanation": _str(),
    }
)

_FOLLOW_UP_SCHEMA = _object(
    {
        "reply_needed": _bool(),
        "explanation": _str(),
        "classification_change": _object(
            {
                "primary": _enum(Primary),
                "priority": _enum(Priority),
                "duplicate_of": _int(),
                "fixed_in": _str(),
            },
            nullable=True,
        ),
        "rerun_reproduction": _bool(),
        "maintainer_stop": _enum(MaintainerStop),
        "stop_source_comment_id": _int(),
        "stop_quote": _str(),
        "recorded_context": _strs(),
    }
)

_SCHEMAS: Mapping[Phase, dict[str, Any]] = {
    Phase.CLASSIFICATION: _CLASSIFICATION_SCHEMA,
    Phase.REPRODUCTION: _REPRODUCTION_SCHEMA,
    Phase.FOLLOW_UP: _FOLLOW_UP_SCHEMA,
}


def schema_for(phase: Phase) -> dict[str, Any]:
    """JSON Schema of the phase's Verdict, as passed to the Harness."""
    return _SCHEMAS[phase]


def validation_errors(schema: Mapping[str, Any], data: object) -> list[str]:
    """Human-readable schema violations of ``data``; empty when it conforms."""
    validator = jsonschema.Draft202012Validator(schema)
    return [
        f"{'/'.join(str(p) for p in err.absolute_path) or '<root>'}: {err.message}"
        for err in validator.iter_errors(data)
    ]


def outcome_problems(phase: Phase, data: Mapping[str, Any]) -> list[str]:
    """Fields a schema-conforming Verdict leaves empty although its outcome needs them.

    The schema given to the Harness only lists required properties; these conditions are
    checked next to it: ``platform_unavailable`` needs ``required_platform`` and
    ``static_findings``, ``needs_info`` needs ``missing_info``.
    """
    if phase is not Phase.REPRODUCTION:
        return []
    outcome = data.get("outcome")
    problems: list[str] = []
    if outcome == ReproductionOutcome.PLATFORM_UNAVAILABLE:
        for name in ("required_platform", "static_findings"):
            if not str(data.get(name, "")).strip():
                problems.append(f"{name}: empty although outcome is {outcome}")
    elif outcome == ReproductionOutcome.NEEDS_INFO and not any(
        str(item).strip() for item in data.get("missing_info") or ()
    ):
        problems.append(f"missing_info: empty although outcome is {outcome}")
    return problems


def parse_verdict(phase: Phase, data: Mapping[str, Any]) -> Verdict:
    """Build the phase's Verdict from an object that already passed ``schema_for(phase)``.

    Properties the schema does not declare are ignored.
    """
    if phase is Phase.CLASSIFICATION:
        return ClassificationVerdict(
            **_known(ClassificationVerdict, data),
            primary=Primary(data["primary"]),
            priority=Priority(data["priority"]),
            code_refs=tuple(data["code_refs"]),
        )
    if phase is Phase.REPRODUCTION:
        return ReproductionVerdict(
            **_known(ReproductionVerdict, data),
            outcome=ReproductionOutcome(data["outcome"]),
            commands=tuple(
                ReproductionCommand(
                    command=c["command"],
                    exit_code=c["exit_code"],
                    output_excerpt=c["output_excerpt"],
                )
                for c in data["commands"]
            ),
            suspected_location=tuple(data["suspected_location"]),
            missing_info=tuple(data["missing_info"]),
        )
    change = data["classification_change"]
    return FollowUpVerdict(
        **_known(FollowUpVerdict, data),
        classification_change=None
        if change is None
        else ClassificationChange(
            primary=Primary(change["primary"]),
            priority=Priority(change["priority"]),
            duplicate_of=change["duplicate_of"],
            fixed_in=change["fixed_in"],
        ),
        maintainer_stop=MaintainerStop(data["maintainer_stop"]),
        recorded_context=tuple(data["recorded_context"]),
    )


_CONVERTED = frozenset(
    {
        "primary",
        "priority",
        "code_refs",
        "outcome",
        "commands",
        "suspected_location",
        "missing_info",
        "classification_change",
        "maintainer_stop",
        "recorded_context",
    }
)


def _known(cls: type, data: Mapping[str, Any]) -> dict[str, Any]:
    """Plain-valued fields of ``cls`` taken verbatim from ``data``."""
    names = {f.name for f in dataclasses.fields(cls)} - _CONVERTED
    return {name: data[name] for name in names}


def downgrade_unaudited(verdict: ReproductionVerdict) -> ReproductionVerdict:
    """The Verdict to act on when the reproduction audit fails: never claim reproduced."""
    return dataclasses.replace(verdict, outcome=ReproductionOutcome.NOT_REPRODUCED)
