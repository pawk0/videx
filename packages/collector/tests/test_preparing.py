"""What ``prepare`` leaves of a file whose reading, inspection or cache entry goes wrong."""

import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from videx_collector import collecting
from videx_collector.cache import CachedFile, CacheError, HashCache
from videx_collector.collecting import prepare, ready
from videx_collector.detection.read import Fragments, Gaps, Timeline
from videx_collector.hashing import FileChangedError, HashCancelled, HashError, HashResult
from videx_collector.inspection import Inspection, InspectionError
from videx_contracts.common import UNKNOWN_TECHNICAL

CHANGED = "The file changed during collection; try again."


def old_file(path: Path, content: bytes = b"video") -> Path:
    """A file last modified an hour ago, so its cache entry is trusted."""
    path.write_bytes(content)
    past = time.time_ns() - 3600 * 1_000_000_000
    os.utime(path, ns=(past, past))
    return path


@pytest.fixture(autouse=True)
def done(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The steps that ran, with no ffprobe behind them."""
    steps: list[str] = []
    hash_file = collecting.hash_file

    def hashing(
        path: Path, progress: Callable[[int, int], None], cancelled: Callable[[], bool] | None
    ) -> HashResult:
        steps.append("hash")
        return hash_file(path, progress, cancelled)

    def inspect(_path: Path, _ffprobe: str | None) -> Inspection:
        steps.append("inspect")
        return Inspection(UNKNOWN_TECHNICAL, ["Duration is unknown."], ())

    def scan(*_args: object) -> Timeline:
        steps.append("scan")
        return Timeline(Gaps(), Fragments())

    monkeypatch.setattr(collecting, "hash_file", hashing)
    monkeypatch.setattr(collecting, "inspect", inspect)
    monkeypatch.setattr(collecting, "scan_timeline", scan)
    return steps


@pytest.mark.parametrize(
    ("error", "state", "message"),
    [
        (HashCancelled("cancelled"), "queued", "Cancelled before it was saved."),
        (FileChangedError("x"), "failed", "The file changed while it was read; try again."),
        (HashError("no access"), "failed", "Hashing failed: no access"),
    ],
)
def test_a_file_that_cannot_be_read_goes_no_further(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    done: list[str],
    error: HashError,
    state: str,
    message: str,
) -> None:
    def failing(*_args: object) -> HashResult:
        raise error

    monkeypatch.setattr(collecting, "hash_file", failing)
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    item = prepare(path, cache=cache)
    assert (item.state, item.message) == (state, message)
    assert item.hashed is None and item.inspection is None and not ready(item)
    assert done == [] and cache.lookup(path) is None


def test_a_file_changed_after_hashing_is_neither_sent_nor_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = old_file(tmp_path / "a.mkv")

    def changing(*_args: object) -> Timeline:
        path.write_bytes(b"another video")
        return Timeline(Gaps(), Fragments())

    monkeypatch.setattr(collecting, "scan_timeline", changing)
    cache = HashCache(tmp_path / "cache.sqlite3")
    item = prepare(path, cache=cache)
    assert (item.state, item.message) == ("failed", CHANGED)
    assert item.hashed is None and item.detections is None and not ready(item)
    assert cache.lookup(path) is None


def test_a_cached_file_that_is_gone_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, done: list[str]
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    prepare(path, cache=cache)
    entry = cache.lookup(path)

    def remembered(_self: HashCache, _path: Path) -> CachedFile | None:
        return entry

    monkeypatch.setattr(HashCache, "lookup", remembered)
    path.unlink()
    done.clear()
    item = prepare(path, cache=cache)
    assert (item.state, item.message) == ("failed", CHANGED)
    assert done == []


def test_a_cache_that_cannot_be_written_only_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_self: HashCache, _path: Path, _entry: CachedFile) -> None:
        raise CacheError("disk full")

    monkeypatch.setattr(HashCache, "store", full)
    item = prepare(old_file(tmp_path / "a.mkv"), cache=HashCache(tmp_path / "cache.sqlite3"))
    assert ready(item) and item.detections is not None
    assert item.warnings == [
        "Duration is unknown.",
        "The local hash cache could not be updated: disk full",
    ]


def test_each_step_runs_only_when_the_cache_cannot_spare_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, done: list[str]
) -> None:
    stored: list[Path] = []
    store = HashCache.store

    def storing(self: HashCache, path: Path, entry: CachedFile) -> None:
        stored.append(path)
        store(self, path, entry)

    monkeypatch.setattr(HashCache, "store", storing)
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")

    def steps(verify: bool = False) -> tuple[list[str], int]:
        done.clear()
        stored.clear()
        prepare(path, cache=cache, verify=verify)
        return list(done), len(stored)

    assert steps() == (["hash", "inspect", "scan"], 1)
    assert steps() == ([], 0)
    assert steps(verify=True) == (["hash", "inspect", "scan"], 1)

    def failing(_path: Path, _ffprobe: str | None) -> Inspection:
        done.append("inspect")
        raise InspectionError("ffprobe was not found")

    monkeypatch.setattr(collecting, "inspect", failing)
    # Without an inspection there is no container to scan by.
    assert steps(verify=True) == (["hash", "inspect"], 1)
    # Asked again next time; the entry stays as it is while that fails.
    assert steps() == (["inspect"], 0)


def test_a_cached_files_progress_is_not_reported(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    seen: list[tuple[int, int]] = []
    prepare(path, cache=cache, progress=lambda done, size: seen.append((done, size)))
    assert seen[-1] == (5, 5)
    seen.clear()
    assert prepare(
        path, cache=cache, progress=lambda done, size: seen.append((done, size))
    ).from_cache
    assert seen == []
