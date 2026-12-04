"""Harness seam: run one phase of an agent session and return its Verdict.

``Harness.run_phase`` is the only contract the rest of kibitzbot uses; ``AgyHarness`` in
``kibitzbot.harness.agy`` is the v1 implementation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from kibitzbot.phases import HARNESS_ERROR_KINDS, ErrorKind, Phase
from kibitzbot.verdict import Verdict


@dataclass(frozen=True, slots=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    total_tokens: int = 0

    def __sub__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens - other.input_tokens,
            output_tokens=self.output_tokens - other.output_tokens,
            thinking_tokens=self.thinking_tokens - other.thinking_tokens,
            cache_read_tokens=self.cache_read_tokens - other.cache_read_tokens,
            total_tokens=self.total_tokens - other.total_tokens,
        )


@dataclass(frozen=True, slots=True)
class SessionUsage:
    """Usage of a conversation: either its running total or one phase's share of it."""

    usage: TokenUsage
    duration_seconds: float
    num_turns: int

    def since(self, previous: SessionUsage | None) -> SessionUsage:
        """This running total minus ``previous``; the whole total when there is none."""
        if previous is None:
            return self
        return SessionUsage(
            usage=self.usage - previous.usage,
            duration_seconds=self.duration_seconds - previous.duration_seconds,
            num_turns=self.num_turns - previous.num_turns,
        )


class SoftDenialBasis(StrEnum):
    """Evidence that a phase's result cannot be trusted as the agent's own tool work.

    The first four mean the Harness skipped a tool call it could not get approval for. The
    last two mean the agent used a tool the run's tool set excludes: a subagent (its tool
    steps and denials never reach the parent's stream) in any run, or web search in a
    Replay run.
    """

    STDERR_AUTO_DENIED = "stderr_auto_denied"
    LOG_SOFT_DENY = "log_soft_deny"
    TOOL_PERMISSION_ERROR = "tool_permission_error"
    COMMAND_WITHOUT_OUTPUT = "command_without_output"
    SUBAGENT_STEP = "subagent_step"
    WEB_SEARCH_NOT_ALLOWED = "web_search_not_allowed"


@dataclass(frozen=True, slots=True)
class SoftDenial:
    basis: SoftDenialBasis
    tool_name: str | None = None
    step_index: int | None = None


@dataclass(frozen=True, slots=True)
class PhaseResult:
    """Outcome of one Harness process.

    ``verdict`` is set only when ``error_kind`` is ``None``. ``cumulative`` is the
    conversation's running usage after this phase and ``usage_delta`` this phase's share
    (``cumulative`` minus the caller's ``prev_cumulative``); both are ``None`` when the
    Harness reported no usage for the conversation. ``duration`` is the wall-clock time
    of the Harness process in seconds.
    """

    verdict: Verdict | None
    conversation_id: str | None
    usage_delta: SessionUsage | None
    cumulative: SessionUsage | None
    duration: float
    soft_denials: tuple[SoftDenial, ...]
    error_kind: ErrorKind | None

    def __post_init__(self) -> None:
        if self.error_kind is not None and self.error_kind not in HARNESS_ERROR_KINDS:
            raise ValueError(f"{self.error_kind} is not a Harness error kind")
        if (self.verdict is None) == (self.error_kind is None):
            raise ValueError("a PhaseResult carries either a verdict or an error kind")


class Harness(Protocol):
    def run_phase(
        self,
        workspace: Path,
        phase: Phase,
        prompt: str,
        schema: Mapping[str, Any],
        conversation_id: str | None,
        model: str | None,
        prev_cumulative: SessionUsage | None,
    ) -> PhaseResult:
        """Run one phase in ``workspace``; resume ``conversation_id`` when given.

        ``schema`` is the phase's Verdict schema (``kibitzbot.verdict.schema_for``);
        ``model`` ``None`` keeps the Harness account's default model.
        """
        ...
