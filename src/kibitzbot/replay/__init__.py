"""Replay: re-triage closed, fixed issues at the commits before and at their fix, and score
the results (``samples`` selects, ``clone`` builds the restricted clone, ``workflow`` runs a
job, ``report`` scores)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from kibitzbot.index.query import IssueIndex
from kibitzbot.replay.clone import SourceClones


@dataclass(frozen=True, slots=True)
class ReplaySetup:
    """What the Orchestrator needs to select and run Replay jobs."""

    index: IssueIndex
    sources: SourceClones
    """The full source clone of a repository, from which restricted clones are built."""
    work_dir: Path
    """Where restricted clones live while their job runs."""
