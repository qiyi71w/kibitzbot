"""Phase names and the failure/audit vocabularies shared by every layer."""

from enum import StrEnum


class Phase(StrEnum):
    CLASSIFICATION = "classification"
    REPRODUCTION = "reproduction"
    FOLLOW_UP = "follow_up"


class ErrorKind(StrEnum):
    """Why a phase failed.

    The first six come from the Harness (``PhaseResult.error_kind``); ``RUNTIME_ERROR`` is
    added by the Phase runner when preparing the run environment (clone, containers, MCP)
    fails. A non-empty error kind on ``PhaseOutcome`` is the only signal of phase failure.
    """

    AUTH_FAILED = "auth_failed"
    QUOTA_EXHAUSTED = "quota_exhausted"
    TIMEOUT = "timeout"
    SCHEMA_INVALID = "schema_invalid"
    SOFT_DENIED = "soft_denied"
    HARNESS_ERROR = "harness_error"
    RUNTIME_ERROR = "runtime_error"


HARNESS_ERROR_KINDS = frozenset(ErrorKind) - {ErrorKind.RUNTIME_ERROR}


class AuditStatus(StrEnum):
    """Result of the phase's evidence audit. A failed audit is not a phase failure."""

    PASSED = "passed"
    FAILED = "failed"
    NOT_APPLICABLE = "not_applicable"
