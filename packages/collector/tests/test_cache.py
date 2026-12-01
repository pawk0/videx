import os
import time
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
