"""Shared cache LRU and periodic image pruning."""

from __future__ import annotations

import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kibitzbot.runtime.cleanup import CacheStore, ImagePruner


def _fill(store: CacheStore, name: str, size: int) -> None:
    path = store.acquire(name)
    (path / "blob").write_bytes(b"x" * size)
    time.sleep(0.01)


def test_caches_over_the_limit_are_removed_least_recently_used_first(tmp_path: Path) -> None:
    store = CacheStore(tmp_path, max_bytes=2500, remove=shutil.rmtree)
    _fill(store, "a", 1000)
    _fill(store, "b", 1000)
    _fill(store, "c", 1000)
    store.acquire("a")  # a is used again: b is now the oldest

    removed = store.enforce(in_use={"a"})

    assert removed == ["b"]
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_dir()) == ["a", "c"]


def test_caches_in_use_are_kept_even_over_the_limit(tmp_path: Path) -> None:
    store = CacheStore(tmp_path, max_bytes=10, remove=shutil.rmtree)
    _fill(store, "a", 1000)

    assert store.enforce(in_use={"a"}) == []
    assert (tmp_path / "a" / "blob").exists()


def test_caches_within_the_limit_are_left_alone(tmp_path: Path) -> None:
    store = CacheStore(tmp_path, max_bytes=5000, remove=shutil.rmtree)
    _fill(store, "a", 1000)
    _fill(store, "b", 1000)

    assert store.enforce() == []


class FakeImages:
    def __init__(self, refs: list[str]) -> None:
        self.refs = list(refs)
        self.pruned = 0

    def images(self, label: str) -> list[tuple[str, str]]:
        return [(ref, f"id-{i}") for i, ref in enumerate(self.refs)]

    def remove_image(self, ref: str) -> bool:
        self.refs.remove(ref)
        return True

    def prune_dangling(self, label: str) -> None:
        self.pruned += 1


def test_image_pruning_runs_once_per_interval_and_keeps_current_tags(tmp_path: Path) -> None:
    now = datetime(2026, 12, 3, tzinfo=UTC)
    images = FakeImages(["kibitz-exec-x:old", "kibitz-exec-x:new", "kibitz-harness:cur"])
    pruner = ImagePruner(
        images, "label", tmp_path / "stamp.json", timedelta(days=1), clock=lambda: now
    )
    current = {"kibitz-exec-x:new", "kibitz-harness:cur"}

    assert pruner.maybe_prune(current) == ["kibitz-exec-x:old"]
    assert images.refs == ["kibitz-exec-x:new", "kibitz-harness:cur"]

    images.refs.append("kibitz-exec-x:older")
    now += timedelta(hours=23)
    assert pruner.maybe_prune(current) is None
    assert "kibitz-exec-x:older" in images.refs

    now += timedelta(hours=1)
    assert pruner.maybe_prune(current) == ["kibitz-exec-x:older"]
    assert images.pruned == 2
