"""Issue workflow states (one state machine per issue)."""

from enum import StrEnum


class IssueState(StrEnum):
    SKIPPED = "skipped"
    """Opened by a Maintainer; not triaged unless a Maintainer @-mentions the bot."""
    QUEUED = "queued"
    CLASSIFYING = "classifying"
    REPRODUCING = "reproducing"
    REPORTED = "reported"
    NEEDS_INFO = "needs-info"
    CLOSED_DUPLICATE = "closed-duplicate"
    STOPPED = "stopped"
    """A Maintainer said the issue is intended design or not an issue; nothing more is done."""
    FAILED = "failed"
    """A phase failed or an evidence audit did not pass; ``retry`` runs the issue again."""


ACTIVE_STATES = frozenset({IssueState.QUEUED, IssueState.CLASSIFYING, IssueState.REPRODUCING})
