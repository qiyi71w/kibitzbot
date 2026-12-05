"""Candidate profiles: Project profiles not deployed in the service, run in Replay only.

``kibitz replay run --candidate <directory>`` reads the repository's profile from a
directory laid out like the service's ``profiles_dir`` (profile YAML, Exec image
definitions under ``images/<name>/``) and checks it as the service checks the profiles it
loads: its format here, the repository's labels in ``Orchestrator.load_candidate``. The
Replay jobs it queues record the profile's content and the content digest of the Exec image
definition it uses (``CandidateSnapshot``), and the service runs them with that snapshot,
never with a profile it loaded, so a repository the service has no profile for can be
replayed too.

Trust boundary (ADR 0005: the profile and the image decide what the service runs, so they
are the operator's): every path a candidate is read from, the candidate directory and each
directory down to the profile file, ``images/`` and the whole image definition directory,
must be owned by root, not writable by group or others, and not a symbolic link. Before
each phase of a job the image definition is checked again: still trusted and still with
the recorded content.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

from kibitzbot.profile import ProjectProfile
from kibitzbot.profiles import ProfileError, load_profiles, parse_profile
from kibitzbot.runtime import images
from kibitzbot.store import CandidateSnapshot, Store

TRUSTED_OWNER = 0
"""The uid that must own every path a candidate is read from: root."""


class CandidateError(ValueError):
    """A candidate profile that cannot be queued; the message names the path or check."""


@dataclass(frozen=True, slots=True)
class Candidate:
    """A candidate profile read and checked for queueing."""

    profile: ProjectProfile
    path: Path
    """The profile file."""
    snapshot: CandidateSnapshot


def load_candidate(directory: Path, repo: str) -> Candidate:
    """``repo``'s profile in the candidate ``directory``, checked for ownership, write
    permissions and format, with the digests its jobs record."""
    if directory.is_symlink():
        raise CandidateError(f"{directory}: a symbolic link; candidate files must be real files")
    try:
        root = directory.resolve(strict=True)
    except OSError as exc:
        raise CandidateError(f"{directory}: {exc.strerror or exc}") from None
    if not root.is_dir():
        raise CandidateError(f"{root}: not a directory")
    loaded = load_profiles(root)
    path = loaded.paths.get(repo.casefold())
    if path is None:
        rejected = "".join(f"; rejected: {error}" for error in loaded.errors)
        raise CandidateError(f"{root}: no usable profile for {repo}{rejected}")
    _check_trusted(_chain(root, path))
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
        profile = parse_profile(yaml.safe_load(text), source=str(path))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CandidateError(f"{path}: cannot read YAML: {exc}") from None
    except ProfileError as exc:
        raise CandidateError(str(exc)) from None
    if profile.repo.casefold() != repo.casefold():
        raise CandidateError(f"{path}: changed while it was read (now for {profile.repo})")
    definition = root / images.PROFILE_IMAGES_DIR / profile.exec_image
    try:
        image = images.exec_image(profile.exec_image, root)
    except OSError as exc:
        # A read failing after open (EIO) names no file: point at the whole definition.
        raise CandidateError(f"{exc.filename or definition}: {exc.strerror or exc}") from None
    except UnicodeDecodeError as exc:
        raise CandidateError(f"{definition / images.EGRESS_FILE}: cannot read: {exc}") from None
    if image.definition is not None:
        _check_definition(root, image.definition.context)
    snapshot = CandidateSnapshot(
        profile=text,
        profile_digest=hashlib.sha256(data).hexdigest(),
        directory=str(root),
        image_digest=images.definition_digest(image),
    )
    return Candidate(profile, path, snapshot)


def snapshot_profile(snapshot: CandidateSnapshot) -> ProjectProfile:
    """The profile a candidate job runs with; ``ProfileError`` when this version of
    kibitzbot no longer accepts it."""
    source = f"candidate profile snapshot {snapshot.profile_digest[:12]}"
    return parse_profile(yaml.safe_load(snapshot.profile), source=source)


def definition_problem(snapshot: CandidateSnapshot, profile: ProjectProfile) -> str | None:
    """Why a candidate job can no longer use the Exec image definition it was queued with
    (removed, changed, unreadable or no longer trusted); ``None`` when it can."""
    root = Path(snapshot.directory)
    where = root / images.PROFILE_IMAGES_DIR / profile.exec_image
    try:
        image = images.exec_image(profile.exec_image, root)
        if image.definition is None:
            if snapshot.image_digest is None:
                return None
            return f"candidate Exec image definition {where} was removed after the job was queued"
        if snapshot.image_digest is None:
            return (
                f"candidate Exec image definition {where} appeared after the job was queued"
                f" with {profile.exec_image!r} as an image used as is"
            )
        _check_definition(root, image.definition.context)
        found = images.content_digest(image.definition.context)
    except CandidateError as exc:
        return f"candidate Exec image definition: {exc}"
    except (OSError, UnicodeDecodeError) as exc:
        return f"candidate Exec image definition {where} cannot be read: {exc}"
    if found != snapshot.image_digest:
        return (
            f"candidate Exec image definition {where} changed after the job was queued"
            f" (sha256 {snapshot.image_digest[:12]} recorded, {found[:12]} now)"
        )
    return None


def retained_images(store: Store, prefix: str) -> set[str]:
    """Tags of the candidate Exec images queued or running Replay jobs still need, built
    from their recorded definitions or named as is: image pruning keeps them."""
    tags = set()
    for snapshot in store.unfinished_candidates():
        try:
            name = snapshot_profile(snapshot).exec_image
        except ProfileError:
            continue  # the job fails before it uses any image
        if snapshot.image_digest is None:
            tags.add(name)
        else:
            tags.add(images.exec_tag(prefix, name, snapshot.image_digest))
    return tags


def _chain(root: Path, target: Path) -> list[Path]:
    """``root`` and every path from it down to ``target``."""
    paths = [root]
    for part in target.relative_to(root).parts:
        paths.append(paths[-1] / part)
    return paths


def _check_definition(root: Path, context: Path) -> None:
    """The image definition directory, the directories above it in the candidate and
    everything in it."""
    _check_trusted(_chain(root, context))

    def unreadable(exc: OSError) -> None:
        raise CandidateError(f"{exc.filename}: {exc.strerror}")

    for directory, dirs, files in os.walk(context, onerror=unreadable):
        _check_trusted(Path(directory) / name for name in (*dirs, *files))


def _check_trusted(paths: Iterable[Path]) -> None:
    for path in paths:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            raise CandidateError(f"{path}: a symbolic link; candidate files must be real files")
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != TRUSTED_OWNER or mode & 0o022:
            raise CandidateError(
                f"{path}: must be owned by root and not writable by group or others"
                f" (owner uid {info.st_uid}, mode {mode:04o})"
            )
