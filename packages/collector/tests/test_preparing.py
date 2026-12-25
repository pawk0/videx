"""How ``prepare`` reads a file, and what it leaves of one whose reading, inspection or cache
entry goes wrong."""

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from videx_collector import collecting
from videx_collector.batch import CollectJob
from videx_collector.cache import CachedFile, CacheError, HashCache
from videx_collector.collecting import prepare, ready
from videx_collector.detection.read import Fragments, Gaps, Timeline
from videx_collector.hashing import FileChangedError, HashCancelled, HashError, HashResult
from videx_collector.inspection import Inspection, InspectionError, ScanCancelled
from videx_contracts.common import UNKNOWN_TECHNICAL

CHANGED = "The file changed during collection; try again."
CHANGED_READING = "The file changed while it was read; try again."
CANCELLED = "Cancelled before it was saved."
WAIT_S = 10.0  # For the other thread, before a test fails.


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
        (HashCancelled("cancelled"), "queued", CANCELLED),
        (FileChangedError("x"), "failed", CHANGED_READING),
        (HashError("no access"), "failed", "Could not read the file: no access"),
    ],
)
def test_a_file_that_cannot_be_read_goes_no_further(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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
    assert item.warnings == [] and cache.lookup(path) is None


def test_a_misnamed_file_is_only_inspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, done: list[str]
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    good = old_file(tmp_path / "a.mkv")
    assert ready(prepare(good, cache=cache))
    done.clear()
    # Not even when the cache knows it from under another name, or when it is to be read anyway.
    path = good.rename(tmp_path / "a.vid")
    for verify in (False, True):
        item = prepare(path, cache=cache, verify=verify)
        assert item.state == "failed" and item.message.startswith("Not collected: .vid is not")
        assert item.hashed is None and item.detections is None and not ready(item)
        assert item.warnings == []
    assert done == ["inspect"] * 2
    other = old_file(tmp_path / "b.mkv")
    job = CollectJob([path, other], None, [], cache, verify=True)
    assert job.bytes_to_read() == [0, other.stat().st_size]

    # Without a usable inspection it is refused all the same.
    def failing(_path: Path, _ffprobe: str | None) -> Inspection:
        raise InspectionError("ffprobe was not found")

    monkeypatch.setattr(collecting, "inspect", failing)
    item = prepare(path)
    assert (item.state, item.warnings) == ("failed", [])
    assert item.message.startswith("Not collected: .vid is not")


def test_a_file_that_is_gone_is_not_inspected(tmp_path: Path, done: list[str]) -> None:
    item = prepare(tmp_path / "gone.mkv")
    assert item.state == "failed" and item.message.startswith("Could not read the file: ")
    assert done == []


def test_a_file_is_hashed_and_scanned_at_the_same_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = threading.Barrier(2, timeout=WAIT_S)
    hash_file = collecting.hash_file

    def hashing(*args: Any) -> HashResult:
        both.wait()
        return hash_file(*args)

    def scan(*_args: object) -> Timeline:
        both.wait()
        return Timeline(Gaps(), Fragments())

    monkeypatch.setattr(collecting, "hash_file", hashing)
    monkeypatch.setattr(collecting, "scan_timeline", scan)
    assert ready(prepare(old_file(tmp_path / "a.mkv")))


def scan_until_stopped(*args: Any) -> Timeline:
    """A packet scan that goes on until its ``cancelled`` argument says so."""
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        if args[4]():
            raise ScanCancelled("cancelled")
        time.sleep(0.01)
    raise AssertionError("the scan was not stopped")


def test_a_failed_hash_stops_the_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*_args: object) -> HashResult:
        raise HashError("bad sector")

    monkeypatch.setattr(collecting, "hash_file", failing)
    monkeypatch.setattr(collecting, "scan_timeline", scan_until_stopped)
    item = prepare(old_file(tmp_path / "a.mkv"))
    assert (item.state, item.message) == ("failed", "Could not read the file: bad sector")


def hash_until_stopped(_path: Path, _progress: object, cancelled: Callable[[], bool]) -> HashResult:
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        if cancelled():
            raise HashCancelled("cancelled")
        time.sleep(0.01)
    raise AssertionError("hashing was not stopped")


def test_cancelling_stops_both(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collecting, "hash_file", hash_until_stopped)
    monkeypatch.setattr(collecting, "scan_timeline", scan_until_stopped)
    item = prepare(old_file(tmp_path / "a.mkv"), cancelled=lambda: True)
    assert (item.state, item.message, item.warnings) == ("queued", CANCELLED, [])


def test_an_unexpected_scan_error_stops_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object) -> Timeline:
        raise RuntimeError("a bug")

    monkeypatch.setattr(collecting, "hash_file", hash_until_stopped)
    monkeypatch.setattr(collecting, "scan_timeline", broken)
    with pytest.raises(RuntimeError, match="a bug"):
        prepare(old_file(tmp_path / "a.mkv"))


def test_a_file_changed_between_inspecting_and_hashing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = old_file(tmp_path / "a.mkv")

    def changing(_path: Path, _ffprobe: str | None) -> Inspection:
        path.write_bytes(b"another video")
        return Inspection(UNKNOWN_TECHNICAL, [], ())

    monkeypatch.setattr(collecting, "inspect", changing)
    cache = HashCache(tmp_path / "cache.sqlite3")
    item = prepare(path, cache=cache)
    assert (item.state, item.message) == ("failed", CHANGED_READING)
    assert item.hashed is None and not ready(item) and cache.lookup(path) is None


def test_a_file_changed_after_hashing_is_neither_sent_nor_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = old_file(tmp_path / "a.mkv")
    hashed = threading.Event()
    hash_file = collecting.hash_file

    def hashing(*args: Any) -> HashResult:
        result = hash_file(*args)
        hashed.set()
        return result

    def changing(*_args: object) -> Timeline:
        assert hashed.wait(WAIT_S)
        path.write_bytes(b"another video")
        return Timeline(Gaps(), Fragments())

    monkeypatch.setattr(collecting, "hash_file", hashing)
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
        assert done[:1] in ([], ["inspect"])  # The hash and the scan come after it, in any order.
        return sorted(done), len(stored)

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
