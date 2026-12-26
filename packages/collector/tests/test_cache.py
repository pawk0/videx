import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from videx_collector import cache as cache_module
from videx_collector.cache import RACY_WINDOW_NS, CachedFile, CacheError, HashCache
from videx_collector.hashing import hash_file
from videx_collector.inspection import Inspection
from videx_contracts.common import PrimaryVideo, TechnicalMetadata

TECHNICAL = TechnicalMetadata(
    duration_us=60_000_000,
    container="matroska",
    primary_video=PrimaryVideo(
        video_codec="hevc", width=1920, height=1080, scan_type="progressive"
    ),
    bitrate_bps=None,
)


def old_file(path: Path, content: bytes = b"videx" * 100) -> Path:
    """A file last modified an hour ago, so its cache entry is trusted."""
    path.write_bytes(content)
    past = time.time_ns() - 3600 * 1_000_000_000
    os.utime(path, ns=(past, past))
    return path


def remember(cache: HashCache, path: Path, inspection: Inspection | None = None) -> CachedFile:
    started = time.time_ns()
    hashed = hash_file(path)
    entry = CachedFile(hashed.fingerprint, hashed.snapshot, started, inspection)
    cache.store(path, entry)
    return entry


def test_unchanged_file_is_found_with_its_inspection(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "sub" / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    assert cache.lookup(path) is None
    entry = remember(cache, path, Inspection(TECHNICAL, ["Scan type is unknown."]))
    found = cache.lookup(path)
    assert found == entry


def test_changed_size_or_mtime_is_a_miss(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path)
    mtime = entry.snapshot.mtime_ns + 1_000_000_000
    os.utime(path, ns=(mtime, mtime))
    assert cache.lookup(path) is None
    old_file(path, b"different, and longer than before" * 100)
    assert cache.lookup(path) is None


def test_recently_modified_file_is_not_trusted(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = tmp_path / "a.mkv"
    path.write_bytes(b"fresh")  # Modified just now: a same-tick write could go unnoticed.
    _ = remember(cache, path)
    assert cache.lookup(path) is None
    entry = remember(cache, old_file(path, b"fresh"))
    assert entry.hashed_at_ns - entry.snapshot.mtime_ns >= RACY_WINDOW_NS
    assert cache.lookup(path) == entry


def test_renamed_file_still_matches(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path)
    if not entry.snapshot.inode:
        pytest.skip("this filesystem reports no file IDs")
    moved = path.rename(tmp_path / "b [vx-v1-abcdef12].mkv")
    found = cache.lookup(moved)
    assert found is not None and found.fingerprint == entry.fingerprint


def keys(cache: HashCache) -> list[str]:
    with closing(sqlite3.connect(cache.path)) as conn:
        return [str(row[0]) for row in conn.execute("SELECT key FROM files ORDER BY key")]


def execute(cache: HashCache, sql: str, *values: object) -> None:
    with closing(sqlite3.connect(cache.path)) as conn, conn:
        _ = conn.execute(sql, values)


def as_stored(cache: HashCache, entry: CachedFile, *, device: int = 0, inode: int = 0) -> str:
    """Make the entry one stored when its file had another device number (and file ID)."""
    now = entry.snapshot
    if not now.inode:
        pytest.skip("this filesystem reports no file IDs")
    key = f"id:{now.device + device}:{now.inode + inode}"
    execute(cache, "UPDATE files SET key = ? WHERE key = ?", key, f"id:{now.device}:{now.inode}")
    return key


def test_file_on_a_remounted_volume_still_matches(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path, Inspection(TECHNICAL))
    _ = as_stored(cache, entry, device=1)
    # Also after a rename, and in a cache from before paths were stored.
    path = path.rename(tmp_path / "b.mkv")
    execute(cache, "UPDATE files SET path = NULL")
    assert cache.lookup(path) == entry
    # The entry moved to the present identity rather than leaving a stale one behind.
    assert keys(cache) == [f"id:{entry.snapshot.device}:{entry.snapshot.inode}"]
    assert cache.lookup(path) == entry


def test_file_renumbered_by_a_remount_matches_by_path(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path)
    # An entry from before paths were stored learns its path when it is next used.
    execute(cache, "UPDATE files SET path = NULL")
    assert cache.lookup(path) == entry
    _ = as_stored(cache, entry, device=1, inode=1)
    assert cache.lookup(path) == entry
    _ = as_stored(cache, entry, device=1, inode=1)
    assert cache.lookup(path.rename(tmp_path / "b.mkv")) is None


def test_file_replaced_at_the_same_path_is_a_miss(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path)
    # Another file ID on the same device, though the size and modification time are the same.
    _ = as_stored(cache, entry, inode=1)
    assert cache.lookup(path) is None


def test_changed_file_on_a_remounted_volume_is_a_miss(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path)
    _ = as_stored(cache, entry, device=1)
    mtime = entry.snapshot.mtime_ns + 1_000_000_000
    os.utime(path, ns=(mtime, mtime))
    assert cache.lookup(path) is None


def test_entries_that_disagree_are_a_miss(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path)
    first = as_stored(cache, entry, device=1)
    _ = remember(cache, path)
    second = as_stored(cache, entry, device=2)
    execute(cache, "UPDATE files SET full_hash = ? WHERE key = ?", "0" * 64, second)
    assert cache.lookup(path) is None
    assert keys(cache) == sorted([first, second])


def test_volumes_that_swap_device_numbers_keep_both_entries(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path)
    stored = as_stored(cache, entry, device=1)
    # A file of the other volume, with the same file ID, holds this file's present key.
    _ = remember(cache, path)
    execute(cache, "UPDATE files SET size = size + 1, path = 'other' WHERE key != ?", stored)
    before = keys(cache)
    assert len(before) == 2
    assert cache.lookup(path) == entry
    assert keys(cache) == before
    assert cache.lookup(path) == entry


@pytest.mark.skipif(sys.platform != "linux", reason="needs a filename that is not valid UTF-8")
def test_filename_that_is_not_valid_unicode_is_cached(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / os.fsdecode(b"caf\xe9.mkv"))
    entry = remember(cache, path)
    assert cache.lookup(path) == entry


def test_new_inspection_version_drops_only_the_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv")
    entry = remember(cache, path, Inspection(TECHNICAL))
    monkeypatch.setattr(cache_module, "INSPECTION_VERSION", 999)
    found = cache.lookup(path)
    assert found is not None
    assert found.fingerprint == entry.fingerprint and found.inspection is None


def test_broken_database_never_stops_collection(tmp_path: Path) -> None:
    db = tmp_path / "cache.sqlite3"
    db.write_bytes(b"this is not a database" * 100)
    cache = HashCache(db)
    path = old_file(tmp_path / "a.mkv")
    assert cache.lookup(path) is None
    with pytest.raises(CacheError):
        _ = remember(cache, path)
