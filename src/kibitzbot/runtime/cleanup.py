"""Bounded shared caches and periodic image pruning.

Worktrees and build output go with each run (``kibitzbot.runtime.environment``). What
outlives a run is bounded here:

- ``CacheStore``: one shared cache directory per Exec image (for example the Maven local
  repository), reused across runs. When their total size exceeds the limit, the least
  recently used caches are removed until it fits; caches in use are never removed.
- ``ImagePruner``: at most once per interval, removes the images carrying its label (the
  instance's own, see ``kibitzbot.runtime.images``) whose tag is not current (an older
  build of a changed definition), and their dangling layers.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

_LAST_USED = ".kibitz-last-used"


@dataclass(frozen=True, slots=True)
class CacheStore:
    root: Path
    max_bytes: int
    remove: Callable[[Path], None]
    """Deletes one cache directory (its files belong to the container user)."""

    def acquire(self, name: str) -> Path:
        """The cache directory for ``name``, marked as used now."""
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        (self.root / f"{name}{_LAST_USED}").write_text(str(time.time()))
        return path

    def enforce(self, in_use: Iterable[str] = ()) -> list[str]:
        """Remove least recently used caches until the total fits; returns removed names."""
        keep = set(in_use)
        entries = (
            [(self._last_used(p.name), p.name, _size(p)) for p in self.root.iterdir() if p.is_dir()]
            if self.root.is_dir()
            else []
        )
        total = sum(size for _, _, size in entries)
        removed: list[str] = []
        for _, name, size in sorted(entries):
            if total <= self.max_bytes:
                break
            if name in keep:
                continue
            self.remove(self.root / name)
            (self.root / f"{name}{_LAST_USED}").unlink(missing_ok=True)
            total -= size
            removed.append(name)
        return removed

    def _last_used(self, name: str) -> float:
        marker = self.root / f"{name}{_LAST_USED}"
        try:
            return float(marker.read_text())
        except (OSError, ValueError):
            return 0.0


def _size(path: Path) -> int:
    total = 0
    for directory, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                continue
    return total


class ImageStore(Protocol):
    def images(self, label: str) -> list[tuple[str, str]]: ...
    def remove_image(self, ref: str) -> bool: ...
    def prune_dangling(self, label: str) -> None: ...


@dataclass(frozen=True, slots=True)
class ImagePruner:
    images: ImageStore
    label: str
    stamp: Path
    """Records when the last pruning ran."""
    interval: timedelta
    clock: Callable[[], datetime]

    def due(self) -> bool:
        try:
            last = datetime.fromisoformat(json.loads(self.stamp.read_text())["last"])
        except (OSError, ValueError, KeyError):
            return True
        return self.clock() - last >= self.interval

    def maybe_prune(self, current: Iterable[str]) -> list[str] | None:
        """Prune when due: returns the removed tags, or ``None`` when not due."""
        if not self.due():
            return None
        keep = set(current)
        removed = [
            ref
            for ref, _ in self.images.images(self.label)
            if ref not in keep and not ref.endswith(":<none>") and self.images.remove_image(ref)
        ]
        self.images.prune_dangling(self.label)
        self.stamp.parent.mkdir(parents=True, exist_ok=True)
        self.stamp.write_text(json.dumps({"last": self.clock().isoformat(), "removed": removed}))
        return removed
