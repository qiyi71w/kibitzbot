"""Run context: which code a run looks at, where its worktrees come from and where its
Exec image definition comes from."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path


class RunMode(StrEnum):
    LIVE = "live"
    REPLAY = "replay"


@dataclass(frozen=True, slots=True)
class ExecImages:
    """The Exec image definitions of a candidate profile's Replay run.

    The definition is resolved under ``profiles_dir`` (the candidate directory, laid out
    like the service's ``profiles_dir``) and must still have the content ``digest``
    recorded when the job was queued; ``None`` records that the profile named an image
    used as is.
    """

    profiles_dir: Path
    digest: str | None


@dataclass(frozen=True, slots=True)
class RunContext:
    """Inputs that pin a run to one repository state.

    - live: ``commit`` is the default-branch HEAD, ``as_of`` is ``None`` and ``source`` is
      the repository's regular clone pool.
    - replay: the caller supplies ``commit``, ``as_of`` and ``source``; ``source`` is a
      restricted clone the caller prepared (history up to ``commit``, no remote).

    The Phase runner creates every worktree (first run and clean re-run alike) from
    ``source`` only and records which source it used. Issue-index queries are cut off at
    ``as_of``. ``exec_images`` is set for a candidate profile's Replay run: its Exec
    containers (first run and re-run alike) come from the candidate's definition, not from
    the service's ``profiles_dir``.
    """

    mode: RunMode
    repo: str
    commit: str
    as_of: datetime | None
    source: Path
    exec_images: ExecImages | None = None

    def __post_init__(self) -> None:
        if not self.repo or "/" not in self.repo:
            raise ValueError(f"repo must be 'owner/name', got {self.repo!r}")
        if not self.commit:
            raise ValueError("commit must be a resolved commit id")
        if self.mode is RunMode.LIVE and self.as_of is not None:
            raise ValueError("a live run has no as_of cutoff")
        if self.mode is RunMode.REPLAY:
            if self.as_of is None:
                raise ValueError("a replay run needs an as_of cutoff")
            if self.as_of.tzinfo is None:
                raise ValueError("as_of must be timezone-aware")

    @classmethod
    def live(cls, repo: str, commit: str, source: Path) -> RunContext:
        return cls(RunMode.LIVE, repo, commit, None, source)

    @classmethod
    def replay(
        cls,
        repo: str,
        commit: str,
        as_of: datetime,
        source: Path,
        exec_images: ExecImages | None = None,
    ) -> RunContext:
        return cls(RunMode.REPLAY, repo, commit, as_of, source, exec_images)
