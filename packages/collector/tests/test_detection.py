"""Detected issues in the collector (docs/DESIGN.md "Detected issues"): the set a collection
sends, the hash cache, and collecting."""

import dataclasses
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from test_end_to_end import client, server  # noqa: F401  (fixtures)
from videx_collector import cache as cache_module
from videx_collector import collecting
from videx_collector.cache import CachedFile, HashCache
from videx_collector.client import VidexClient
from videx_collector.collecting import collect_one, prepare
from videx_collector.detection import detection_set
from videx_collector.detection.read import (
    ZERO_BLOCK,
    Continuity,
    Fragments,
    Gaps,
    Timeline,
    ZeroBlocks,
)
from videx_collector.detection.repeats import Repeats
from videx_collector.hashing import hash_file
from videx_collector.inspection import Inspection, ScanCancelled, UnreadableFile
from videx_contracts.common import UNKNOWN_TECHNICAL, PrimaryVideo, TechnicalMetadata
from videx_contracts.detections import (
    CHECKS_VERSIONS,
    PROBE_CHECKS_VERSION,
    READ_CHECKS_VERSION,
    CheckGroup,
    ChecksRun,
    DetectionInput,
)

MIB = ZERO_BLOCK


def data_block(n: int = 1) -> bytes:
    return (b"\x01" + bytes(MIB - 1)) * n  # No block is all zero: each has a byte set.


def codes(found: list[DetectionInput]) -> list[str]:
    return [d.code for d in found]


PROBED = ChecksRun(version=PROBE_CHECKS_VERSION, complete=True)
READ = ChecksRun(version=READ_CHECKS_VERSION, complete=True)
READ_IN_PART = ChecksRun(version=READ_CHECKS_VERSION, complete=False)


def test_detection_set_reports_each_group_that_ran() -> None:
    zero = ZeroBlocks(2, 0)
    silent = (DetectionInput(code="audio_missing"),)
    gapped = Gaps(1, 4_000_000, 2_000_000, True, 0)
    assert detection_set(None, None, None) is None
    full = detection_set(zero, silent, Timeline(gapped, Fragments()))
    assert full is not None and full.complete
    assert (full.probe, full.read) == (PROBED, READ)
    assert codes(full.items) == ["audio_missing", "timestamp_gaps", "zero_filled_blocks"]
    no_gap_scan = detection_set(zero, silent, None)
    assert no_gap_scan is not None and not no_gap_scan.complete
    assert (no_gap_scan.probe, no_gap_scan.read) == (PROBED, READ_IN_PART)
    assert codes(no_gap_scan.items) == ["audio_missing", "zero_filled_blocks"]
    for timeline in (Timeline(), Timeline(Gaps(), None), Timeline(None, Fragments())):
        incomplete = detection_set(zero, silent, timeline)
        assert incomplete is not None and incomplete.read == READ_IN_PART
    partial = detection_set(None, silent, Timeline(Gaps(), Fragments()))
    assert partial is not None and partial.read == READ_IN_PART
    # Not read: the read checks make no claim.
    unread = detection_set(None, silent, None)
    assert unread is not None and (unread.probe, unread.read) == (PROBED, None)
    assert codes(unread.items) == ["audio_missing"]
    # Not inspected: the probe checks make no claim.
    uninspected = detection_set(ZeroBlocks(), None, None)
    assert uninspected is not None and (uninspected.probe, uninspected.read) == (
        None,
        READ_IN_PART,
    )
    assert uninspected.items == []


def raise_version(monkeypatch: pytest.MonkeyPatch, group: CheckGroup) -> int:
    """Raise one group's version, as a newer collector would; returns the new version."""
    name = f"{group.upper()}_CHECKS_VERSION"
    newer = CHECKS_VERSIONS[group] + 1
    monkeypatch.setattr(cache_module, name, newer)
    monkeypatch.setattr(f"videx_collector.detection.{name}", newer)
    return newer


# ---------------------------------------------------------------- cache


def old_file(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    past = time.time_ns() - 3600 * 1_000_000_000
    os.utime(path, ns=(past, past))
    return path


TECHNICAL = TechnicalMetadata(
    duration_us=60_000_000,
    container="matroska",
    primary_video=PrimaryVideo(
        video_codec="hevc", width=1920, height=1080, scan_type="progressive"
    ),
    bitrate_bps=None,
)
SILENT = (DetectionInput(code="audio_missing"),)


def test_cache_keeps_zero_blocks_and_ffprobe_findings(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(MIB))
    hashed = hash_file(path)
    entry = CachedFile(
        hashed.fingerprint,
        hashed.snapshot,
        time.time_ns(),
        Inspection(TECHNICAL, [], SILENT),
        hashed.zero_blocks,
        Timeline(
            Gaps(2, 4_000_000, 2_500_000, False, 1),
            Fragments(True, True, True, 1, 1, 4096),
            Continuity(3, 4_100_000),
            912_345,
            Repeats(1, 8_000_000, 4_000_000),
        ),
        READ_CHECKS_VERSION,
    )
    cache.store(path, entry)
    assert cache.lookup(path) == entry
    unnumbered = dataclasses.replace(
        entry, timeline=Timeline(None, Fragments(fragmented=True), repeats=None)
    )
    cache.store(path, unnumbered)
    assert cache.lookup(path) == unnumbered
    unscanned = CachedFile(hashed.fingerprint, hashed.snapshot, time.time_ns(), None, None, None)
    cache.store(path, unscanned)
    assert cache.lookup(path) == unscanned


@pytest.mark.parametrize("group", ["probe", "read"])
def test_a_new_version_drops_only_its_groups_cached_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, group: CheckGroup
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(MIB))
    hashed = hash_file(path)
    entry = CachedFile(
        hashed.fingerprint,
        hashed.snapshot,
        time.time_ns(),
        Inspection(TECHNICAL, [], SILENT),
        hashed.zero_blocks,
        Timeline(Gaps(), Fragments()),
    )
    cache.store(path, entry)
    raise_version(monkeypatch, group)
    found = cache.lookup(path)
    assert found is not None
    assert found.fingerprint == hashed.fingerprint
    if group == "probe":  # The inspection runs again; the read checks are kept.
        assert found.inspection is None
        assert (found.zero_blocks, found.timeline) == (entry.zero_blocks, entry.timeline)
        assert found.full_read_current
    else:  # The read checks need a read; the inspection is kept.
        assert found.inspection == entry.inspection
        assert found.zero_blocks is None and found.timeline is None
        assert not found.full_read_current


def test_a_cache_from_before_detections_is_upgraded(tmp_path: Path) -> None:
    database = tmp_path / "cache.sqlite3"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute(
            "CREATE TABLE files (key TEXT PRIMARY KEY, size INTEGER NOT NULL,"
            " mtime_ns INTEGER NOT NULL, hash_algorithm TEXT NOT NULL, full_hash TEXT NOT NULL,"
            " hashed_at_ns INTEGER NOT NULL, inspection_version INTEGER, technical TEXT,"
            " warnings TEXT)"
        )
    cache = HashCache(database)
    path = old_file(tmp_path / "a.mkv", data_block())
    hashed = hash_file(path)
    entry = CachedFile(
        hashed.fingerprint,
        hashed.snapshot,
        time.time_ns(),
        None,
        hashed.zero_blocks,
        full_read_version=READ_CHECKS_VERSION,
    )
    cache.store(path, entry)
    assert cache.lookup(path) == entry


def test_an_upgraded_cache_keeps_the_version_of_each_files_last_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As while the read version was still the one version from before the split.
    monkeypatch.setattr(cache_module, "READ_CHECKS_VERSION", PROBE_CHECKS_VERSION)
    database = tmp_path / "cache.sqlite3"
    cache = HashCache(database)
    read, spared = (old_file(tmp_path / n, data_block()) for n in ("read.mkv", "spared.mkv"))
    for path in (read, spared):
        hashed = hash_file(path)
        zeros = hashed.zero_blocks if path is read else None
        cache.store(
            path, CachedFile(hashed.fingerprint, hashed.snapshot, time.time_ns(), None, zeros)
        )
    # As a cache from before 0.19.0: one version, named as then, for every check.
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("ALTER TABLE files DROP COLUMN read_checks_version")
        conn.execute("ALTER TABLE files RENAME COLUMN probe_checks_version TO detector_version")
        conn.execute("UPDATE files SET detector_version = ?", (PROBE_CHECKS_VERSION,))
    upgraded = HashCache(database)
    _ = upgraded.lookup(read)  # The first connection upgrades the cache.
    assert sorted(versions(upgraded), key=lambda v: v[1] is None) == [
        (PROBE_CHECKS_VERSION, PROBE_CHECKS_VERSION),
        (PROBE_CHECKS_VERSION, None),
    ]
    found = upgraded.lookup(read)
    assert found is not None and found.full_read_current
    found = upgraded.lookup(spared)
    assert found is not None and not found.full_read_current


def test_a_cache_from_0_19_takes_the_versions_names_of_the_groups(tmp_path: Path) -> None:
    database = tmp_path / "cache.sqlite3"
    path = old_file(tmp_path / "a.mkv", data_block())
    hashed = hash_file(path)
    entry = CachedFile(
        hashed.fingerprint,
        hashed.snapshot,
        time.time_ns(),
        Inspection(TECHNICAL, [], SILENT),
        hashed.zero_blocks,
        Timeline(Gaps(), Fragments()),
        READ_CHECKS_VERSION,
    )
    HashCache(database).store(path, entry)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("ALTER TABLE files RENAME COLUMN probe_checks_version TO detector_version")
        conn.execute(
            "ALTER TABLE files RENAME COLUMN read_checks_version TO full_read_detector_version"
        )
    upgraded = HashCache(database)
    assert upgraded.lookup(path) == entry  # Nothing is inspected or read again.
    assert versions(upgraded) == [(PROBE_CHECKS_VERSION, READ_CHECKS_VERSION)]
    with closing(sqlite3.connect(database)) as conn:
        names = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    assert not names & {"detector_version", "full_read_detector_version"}


def test_old_columns_an_older_collector_added_again_are_left_alone(tmp_path: Path) -> None:
    database = tmp_path / "cache.sqlite3"
    path = old_file(tmp_path / "a.mkv", data_block())
    hashed = hash_file(path)
    entry = CachedFile(
        hashed.fingerprint, hashed.snapshot, time.time_ns(), None, hashed.zero_blocks
    )
    HashCache(database).store(path, entry)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("ALTER TABLE files ADD COLUMN detector_version INTEGER")
        conn.execute("ALTER TABLE files ADD COLUMN full_read_detector_version INTEGER")
        conn.execute("UPDATE files SET detector_version = 1, full_read_detector_version = 1")
    upgraded = HashCache(database)
    found = upgraded.lookup(path)
    assert found is not None and found.full_read_current
    assert versions(upgraded) == [(None, READ_CHECKS_VERSION)]


# ---------------------------------------------------------------- preparing and saving


@pytest.fixture
def silent_inspection(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_inspect(path: Path, ffprobe: str | None = None) -> Inspection:
        del path, ffprobe
        return Inspection(TECHNICAL, [], SILENT)

    def fake_scan(path: Path, container: str | None, ffprobe: str | None, *_: object) -> Timeline:
        del path, container, ffprobe
        return Timeline(Gaps(), Fragments())

    monkeypatch.setattr(collecting, "inspect", fake_inspect)
    monkeypatch.setattr(collecting, "scan_timeline", fake_scan)


@pytest.mark.usefixtures("silent_inspection")
def test_prepare_sends_a_complete_set_after_a_read(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(2 * MIB))
    item = prepare(path, cache=cache)
    assert item.detections is not None and item.detections.complete
    assert codes(item.detections.items) == ["audio_missing", "zero_filled_blocks"]
    assert "Detected: The file has no audio track." in item.warnings
    # From the cache, without reading the file again: the same complete set.
    again = prepare(path, cache=cache)
    assert again.from_cache and not again.needs_read
    assert again.detections == item.detections


@pytest.mark.usefixtures("silent_inspection")
def test_the_extension_warning_follows_a_rename(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.ts", data_block())
    item = prepare(path, cache=cache)
    assert item.hashed is not None and item.inspection is not None
    label = "Matroska or WebM"
    warning = f"The extension .ts does not match the file's container, which is {label}."
    assert item.warnings.count(warning) == 1
    # It is about the name, not the bytes: nothing of it is sent or remembered.
    assert item.detections is not None and codes(item.detections.items) == ["audio_missing"]
    assert warning not in item.inspection.warnings
    if not item.hashed.snapshot.inode:
        pytest.skip("this filesystem reports no file IDs")
    renamed = prepare(path.rename(tmp_path / "a.mkv"), cache=cache)
    assert renamed.from_cache and not any("extension" in w for w in renamed.warnings)


@pytest.mark.usefixtures("silent_inspection")
def test_prepare_from_a_cache_entry_read_under_an_older_version_leaves_out_the_read_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(2 * MIB))
    prepare(path, cache=cache)
    newer = raise_version(monkeypatch, "read")
    item = prepare(path, cache=cache)
    assert item.from_cache
    assert item.detections is not None and not item.detections.complete
    assert (item.detections.probe, item.detections.read) == (PROBED, None)
    assert codes(item.detections.items) == ["audio_missing"]
    assert item.needs_read and collecting.NEEDS_READ_WARNING in item.warnings
    # Re-reading makes it complete again.
    verified = prepare(path, cache=cache, verify=True)
    assert verified.detections is not None and verified.detections.complete
    assert verified.detections.read == ChecksRun(version=newer, complete=True)
    assert not verified.needs_read and collecting.NEEDS_READ_WARNING not in verified.warnings
    # And the cache then remembers every check.
    again = prepare(path, cache=cache)
    assert again.from_cache and not again.needs_read


@pytest.mark.usefixtures("silent_inspection")
def test_a_new_probe_version_inspects_known_files_again_without_reading_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(2 * MIB))
    prepare(path, cache=cache)
    newer = raise_version(monkeypatch, "probe")
    inspected: list[Path] = []
    inspect = collecting.inspect

    def counting_inspect(path: Path, ffprobe: str | None = None) -> Inspection:
        inspected.append(path)
        return inspect(path, ffprobe)

    monkeypatch.setattr(collecting, "inspect", counting_inspect)
    item = prepare(path, cache=cache, read_outdated=True)
    assert inspected == [path]
    assert item.from_cache and item.inspected_again and not item.needs_read
    assert item.detections is not None and item.detections.complete
    assert item.detections.probe == ChecksRun(version=newer, complete=True)
    assert item.detections.read == READ
    assert codes(item.detections.items) == ["audio_missing", "zero_filled_blocks"]
    assert versions(cache) == [(newer, READ_CHECKS_VERSION)]


@pytest.mark.usefixtures("silent_inspection")
def test_read_outdated_reads_only_files_read_under_an_older_read_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(2 * MIB))
    prepare(path, cache=cache)
    # Read under the current version: the cache is used.
    current = prepare(path, cache=cache, read_outdated=True)
    assert current.from_cache and not current.needs_read
    newer = raise_version(monkeypatch, "read")
    # Without the option, a collection from the cache runs the probe checks, but the cache
    # still records the last read under the old read version.
    spared = prepare(path, cache=cache)
    assert spared.from_cache and spared.needs_read
    assert versions(cache) == [(PROBE_CHECKS_VERSION, READ_CHECKS_VERSION)]
    found = cache.lookup(path)
    assert found is not None and found.inspection is not None and not found.full_read_current
    item = prepare(path, cache=cache, read_outdated=True)
    assert not item.from_cache and not item.needs_read
    assert item.detections is not None and item.detections.complete
    assert versions(cache) == [(PROBE_CHECKS_VERSION, newer)]
    again = prepare(path, cache=cache, read_outdated=True)
    assert again.from_cache and not again.needs_read


def versions(cache: HashCache) -> list[tuple[int | None, int | None]]:
    """Each cache row's probe and read versions."""
    with closing(sqlite3.connect(cache.path)) as conn:
        return conn.execute(
            "SELECT probe_checks_version, read_checks_version FROM files"
        ).fetchall()


def test_the_note_counts_files_that_need_a_read() -> None:
    assert collecting.needs_read_note(0) == ""
    assert collecting.needs_read_note(1) == (
        "1 file was not read again, so its detected issues are incomplete; right-click it "
        "and choose Read again to complete them."
    )
    assert collecting.needs_read_note(3).startswith("3 files were not read again,")


@pytest.mark.usefixtures("silent_inspection")
def test_a_gap_scan_that_cannot_run_leaves_the_set_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unscannable(*_args: object) -> Timeline:
        return Timeline(None, Fragments())

    monkeypatch.setattr(collecting, "scan_timeline", unscannable)
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block())
    item = prepare(path, cache=cache)
    assert item.detections is not None and not item.detections.complete
    assert any("could not be checked" in w for w in item.warnings)
    # The cache remembers that the scan did not run, so the file can be read again.
    again = prepare(path, cache=cache)
    assert again.from_cache and again.detections == item.detections
    assert again.needs_read and collecting.NEEDS_READ_WARNING in again.warnings

    # Fragments without start times or numbers: no read can check them, so none is asked for.
    def uncheckable(*_args: object) -> Timeline:
        return Timeline(None, Fragments(fragmented=True))

    monkeypatch.setattr(collecting, "scan_timeline", uncheckable)
    assert not prepare(path, cache=cache, verify=True).from_cache
    again = prepare(path, cache=cache)
    assert again.from_cache and not again.needs_read
    assert again.detections is not None and not again.detections.complete


@pytest.mark.usefixtures("silent_inspection")
def test_probe_checks_that_could_not_finish_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unfinished(path: Path, ffprobe: str | None = None) -> Inspection:
        del path, ffprobe
        return Inspection(TECHNICAL, [], None)

    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block())
    with monkeypatch.context() as failing:
        failing.setattr(collecting, "inspect", unfinished)
        item = prepare(path, cache=cache)
    assert item.detections is not None and item.detections.probe is None
    again = prepare(path, cache=cache)
    assert again.from_cache and again.detections is not None
    assert again.detections.probe == PROBED and again.detections.complete
    # Finished now, so the cache is enough.
    monkeypatch.setattr(collecting, "inspect", unfinished)
    assert prepare(path, cache=cache).detections == again.detections


def test_an_unreadable_file_is_reported_in_an_incomplete_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = DetectionInput(code="unreadable")

    def unreadable(path: Path, ffprobe: str | None = None) -> Inspection:
        del path, ffprobe
        raise UnreadableFile("ffprobe could not read this file", (issue,))

    monkeypatch.setattr(collecting, "inspect", unreadable)
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mp4", data_block() + bytes(MIB))
    for from_cache in (False, True):
        item = prepare(path, cache=cache)
        assert item.from_cache is from_cache and item.detections is not None
        # Incomplete, so a later run that can read the file replaces it.
        assert item.detections.probe == ChecksRun(version=PROBE_CHECKS_VERSION, complete=False)
        assert codes(item.detections.items) == ["unreadable", "zero_filled_blocks"]
        assert any(w.startswith("Inspection failed: ") for w in item.warnings)
        assert not item.needs_read  # Reading it again would find no more.


@pytest.mark.usefixtures("silent_inspection")
def test_prepare_reports_gaps_and_splits_progress_between_hash_and_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Gaps(1, 4_000_000, 2_000_000, True, 0)

    def scan(
        path: Path,
        container: str | None,
        ffprobe: str | None,
        progress: Any,
        cancelled: Any,
        primary_index: int | None,
        declared_us: int | None,
    ) -> Timeline:
        del path, container, ffprobe, cancelled, primary_index
        assert declared_us == TECHNICAL.duration_us
        progress(0)
        progress(size)
        return Timeline(found, Fragments())

    monkeypatch.setattr(collecting, "scan_timeline", scan)
    path = old_file(tmp_path / "a.mkv", data_block(2))
    size = path.stat().st_size
    seen: list[int] = []
    item = prepare(path, progress=lambda done, _total: seen.append(done))
    assert seen[0] <= size // 2 and size // 2 in seen and seen[-1] == size
    assert seen == sorted(seen)
    assert item.detections is not None and item.detections.complete
    assert codes(item.detections.items) == ["audio_missing", "timestamp_gaps"]
    detected = [w for w in item.warnings if w.startswith("Detected: ")]
    # In display order, not the set's code order: the gap before the missing audio.
    assert detected[0].startswith("Detected: The timestamps jump 2.0 s at 0:04")
    assert detected[1] == "Detected: The file has no audio track."


@pytest.mark.usefixtures("silent_inspection")
def test_fragment_numbers_complete_a_set_the_timestamps_cannot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holes = Fragments(fragmented=True, numbered=True, missing=2, holes=1, first_offset=3 * MIB)

    def untimed(*_args: object) -> Timeline:
        return Timeline(None, holes)

    monkeypatch.setattr(collecting, "scan_timeline", untimed)
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mp4", data_block(2))
    seen: list[int] = []
    item = prepare(path, cache=cache, progress=lambda done, _total: seen.append(done))
    # The packet scan did not run, yet the file's progress still ends full.
    assert seen[-1] == path.stat().st_size
    assert item.detections is not None and item.detections.complete
    assert codes(item.detections.items) == ["audio_missing", "missing_fragments"]
    assert not any("could not be checked" in w for w in item.warnings)
    assert (
        "Detected: 2 fragments are missing from the numbering, 3 MiB into the file: part of the "
        "download may be missing."
    ) in item.warnings
    again = prepare(path, cache=cache)
    assert again.from_cache and again.detections == item.detections


@pytest.mark.usefixtures("silent_inspection")
def test_cancelling_the_gap_scan_leaves_the_file_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cancelled_scan(*_args: object) -> Timeline:
        raise ScanCancelled("cancelled")

    monkeypatch.setattr(collecting, "scan_timeline", cancelled_scan)
    item = prepare(old_file(tmp_path / "a.mkv", data_block()))
    assert item.state == "queued" and not collecting.ready(item)
    assert item.message == "Cancelled before it was saved."


def test_prepare_without_ffprobe_sends_only_the_read_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_ffprobe(path: Path, ffprobe: str | None = None) -> Inspection:
        del path, ffprobe
        raise collecting.InspectionError("ffprobe was not found")

    monkeypatch.setattr(collecting, "inspect", no_ffprobe)
    item = prepare(old_file(tmp_path / "a.mkv", data_block() + bytes(MIB)))
    assert item.inspection is not None and item.inspection.technical == UNKNOWN_TECHNICAL
    assert item.detections is not None and not item.detections.complete
    assert codes(item.detections.items) == ["zero_filled_blocks"]


@pytest.mark.usefixtures("silent_inspection")
def test_collected_detections_reach_the_catalog(
    tmp_path: Path,
    client: VidexClient,  # noqa: F811  (the imported fixture)
) -> None:
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(MIB))
    item = collect_one(client, path)
    assert item.state == "saved" and item.result is not None
    stored = client.file(item.result.file_id)
    assert (stored.probe_checks, stored.read_checks) == (PROBED, READ)
    assert stored.detections_complete
    assert [d.code for d in stored.detections] == ["audio_missing", "zero_filled_blocks"]


@pytest.mark.usefixtures("silent_inspection")
def test_the_video_stream_size_is_sent_after_a_read_and_from_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def scan(*_: object) -> Timeline:
        return Timeline(Gaps(), Fragments(), video_bytes=912_345)

    monkeypatch.setattr(collecting, "scan_timeline", scan)
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block())
    for from_cache in (False, True):
        item = prepare(path, cache=cache)
        assert item.from_cache is from_cache and item.inspection is not None
        assert item.inspection.technical.video_stream_bytes == 912_345
