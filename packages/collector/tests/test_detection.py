"""Detected issues in the collector (docs/DESIGN.md "Detected issues")."""

import os
import shutil
import sqlite3
import subprocess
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
from videx_collector.detection import (
    DETECTOR_VERSION,
    ZERO_BLOCK,
    ZeroBlocks,
    ZeroScan,
    detection_set,
    probe_detections,
    stream_ends,
)
from videx_collector.hashing import hash_file
from videx_collector.inspection import Inspection, inspect
from videx_contracts.common import UNKNOWN_TECHNICAL, PrimaryVideo, TechnicalMetadata
from videx_contracts.detections import DetectionInput

MIB = ZERO_BLOCK


def data_block(n: int = 1) -> bytes:
    return (b"\x01" + bytes(MIB - 1)) * n  # No block is all zero: each has a byte set.


# ---------------------------------------------------------------- zero-filled blocks


def test_zero_scan_counts_aligned_blocks() -> None:
    scan = ZeroScan()
    scan.feed(0, data_block() + bytes(MIB) + data_block())
    scan.feed(3 * MIB, bytes(2 * MIB) + bytes(MIB - 1))  # A partial last block is too small.
    assert scan.result() == ZeroBlocks(3, MIB)


def test_zero_scan_skips_blocks_cut_by_a_chunk_boundary() -> None:
    scan = ZeroScan()
    scan.feed(MIB // 2, bytes(MIB))  # Covers half of two blocks.
    assert scan.result() == ZeroBlocks()
    assert ZeroBlocks().detection() is None


def test_hashing_finds_zero_filled_blocks(tmp_path: Path) -> None:
    path = tmp_path / "unfinished.mkv"
    path.write_bytes(data_block(20) + bytes(3 * MIB) + data_block(1) + bytes(MIB // 2))
    result = hash_file(path).zero_blocks
    assert result == ZeroBlocks(3, 20 * MIB)
    detection = None if result is None else result.detection()
    assert detection == DetectionInput(
        code="zero_filled_blocks", details={"blocks": 3, "first_offset": 20 * MIB}
    )
    clean = tmp_path / "clean.mkv"
    clean.write_bytes(data_block(2))
    assert hash_file(clean).zero_blocks == ZeroBlocks()


# ---------------------------------------------------------------- ffprobe checks

VIDEO = {"index": 0, "codec_type": "video"}
AUDIO = {"index": 1, "codec_type": "audio"}


def probe(*streams: dict[str, Any], start: str = "0.000000") -> dict[str, Any]:
    return {"streams": list(streams), "format": {"start_time": start}}


def packet(
    index: int, pts: str | None, duration: str = "0.040000", dts: str | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {"stream_index": index, "duration_time": duration}
    if pts is not None:
        out["pts_time"] = pts
    if dts is not None:
        out["dts_time"] = dts
    return out


def codes(found: list[DetectionInput]) -> list[str]:
    return [d.code for d in found]


def test_stream_ends_use_pts_else_dts_from_the_start_time() -> None:
    packets = [
        packet(0, "10.000000"),
        packet(0, "12.000000"),
        packet(0, "11.000000"),  # Out of order, as with B-frames.
        packet(1, None, dts="11.500000"),
        packet(1, "N/A"),
        {"stream_index": "x"},
    ]
    assert stream_ends(packets, 1_000_000) == {0: 11_040_000, 1: 10_540_000}


def test_a_complete_file_has_no_issues() -> None:
    packets = [packet(0, "59.960000"), packet(1, "59.980000", "0.020000")]
    assert probe_detections(probe(VIDEO, AUDIO), 0, 60_000_000, packets, None) == []


def test_truncated() -> None:
    packets = [packet(0, "30.000000"), packet(1, "30.000000")]
    found = probe_detections(probe(VIDEO, AUDIO), 0, 60_000_000, packets, None)
    assert found == [
        DetectionInput(
            code="truncated", details={"declared_us": 60_000_000, "ends_at_us": 30_040_000}
        )
    ]
    # Within the tolerance: not cut off.
    near = [packet(0, "57.960000"), packet(1, "57.960000")]
    assert probe_detections(probe(VIDEO, AUDIO), 0, 60_000_000, near, None) == []


def test_lengths_are_measured_from_the_start_time() -> None:
    packets = [packet(0, "61.360000"), packet(1, "61.380000")]
    found = probe_detections(probe(VIDEO, AUDIO, start="1.400000"), 0, 60_000_000, packets, None)
    assert found == []


def test_audio_missing_and_length_mismatch() -> None:
    packets = [packet(0, "59.960000")]
    assert codes(probe_detections(probe(VIDEO), 0, 60_000_000, packets, None)) == ["audio_missing"]
    short = [packet(0, "59.960000"), packet(1, "50.000000")]
    found = probe_detections(probe(VIDEO, AUDIO), 0, 60_000_000, short, None)
    assert found == [
        DetectionInput(
            code="audio_video_length_mismatch",
            details={"video_ends_at_us": 60_000_000, "audio_ends_at_us": 50_040_000},
        )
    ]


def test_audio_that_ended_before_the_tail_that_was_read() -> None:
    packets = [packet(0, "7199.960000")]
    found = probe_detections(probe(VIDEO, AUDIO), 0, 7_200_000_000, packets, None)
    assert found == [
        DetectionInput(
            code="audio_video_length_mismatch",
            details={"video_ends_at_us": 7_200_000_000, "audio_ends_before_us": 7_140_000_000},
        )
    ]


def test_length_checks_need_a_declared_duration_and_the_tail() -> None:
    assert probe_detections(probe(VIDEO, AUDIO), 0, None, None, None) == []
    assert probe_detections(probe(VIDEO, AUDIO), 0, 60_000_000, [], None) == []


def test_mixed_interlacing() -> None:
    sampled = [{"interlaced_frame": 1}] * 3 + [{"interlaced_frame": 0}] * 27
    found = probe_detections(probe(VIDEO, AUDIO), 0, None, None, sampled)
    assert found == [
        DetectionInput(
            code="mixed_interlacing", details={"interlaced_frames": 3, "sampled_frames": 30}
        )
    ]
    uniform = [{"interlaced_frame": 1}] * 30
    assert probe_detections(probe(VIDEO, AUDIO), 0, None, None, uniform) == []


def test_found_issues_are_sorted_by_code() -> None:
    sampled = [{"interlaced_frame": 1}, {"interlaced_frame": 0}]
    packets = [packet(0, "10.000000")]
    found = probe_detections(probe(VIDEO), 0, 60_000_000, packets, sampled)
    assert codes(found) == ["audio_missing", "mixed_interlacing", "truncated"]


def test_detection_set_completeness() -> None:
    zero = ZeroBlocks(2, 0)
    silent = (DetectionInput(code="audio_missing"),)
    assert detection_set(None, None) is None
    full = detection_set(zero, silent)
    assert full is not None and full.complete and full.detector_version == DETECTOR_VERSION
    assert codes(full.items) == ["audio_missing", "zero_filled_blocks"]
    partial = detection_set(None, silent)
    assert partial is not None and not partial.complete
    unread = detection_set(ZeroBlocks(), None)
    assert unread is not None and not unread.complete and unread.items == []


# ---------------------------------------------------------------- with real FFmpeg


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is not installed")
def test_checks_on_real_files(tmp_path: Path) -> None:
    def make(name: str, audio_seconds: int | None) -> Path:
        path = tmp_path / name
        args = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i"]
        args.append("testsrc=size=160x120:rate=25:duration=12")
        if audio_seconds is not None:
            args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={audio_seconds}"]
        args += ["-c:v", "libx264", "-preset", "ultrafast"]
        if audio_seconds is not None:
            args += ["-c:a", "aac"]
        subprocess.run([*args, str(path)], check=True)
        return path

    def found(path: Path) -> list[str]:
        result = inspect(path)
        assert result.detections is not None
        return codes(list(result.detections))

    full = make("full.mkv", 12)
    assert found(full) == []
    cut = tmp_path / "cut.mkv"
    cut.write_bytes(full.read_bytes()[: full.stat().st_size * 6 // 10])
    assert found(cut) == ["truncated"]
    assert found(make("silent.mp4", None)) == ["audio_missing"]
    assert found(make("short-audio.mkv", 5)) == ["audio_video_length_mismatch"]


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
    )
    cache.store(path, entry)
    assert cache.lookup(path) == entry


def test_a_new_detector_version_drops_cached_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(MIB))
    hashed = hash_file(path)
    cache.store(
        path,
        CachedFile(
            hashed.fingerprint,
            hashed.snapshot,
            time.time_ns(),
            Inspection(TECHNICAL, [], SILENT),
            hashed.zero_blocks,
        ),
    )
    monkeypatch.setattr(cache_module, "DETECTOR_VERSION", DETECTOR_VERSION + 1)
    found = cache.lookup(path)
    assert found is not None
    assert found.fingerprint == hashed.fingerprint
    assert found.inspection is None and found.zero_blocks is None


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
        hashed.fingerprint, hashed.snapshot, time.time_ns(), None, hashed.zero_blocks
    )
    cache.store(path, entry)
    assert cache.lookup(path) == entry


# ---------------------------------------------------------------- preparing and saving


@pytest.fixture
def silent_inspection(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_inspect(path: Path, ffprobe: str | None = None) -> Inspection:
        del path, ffprobe
        return Inspection(TECHNICAL, [], SILENT)

    monkeypatch.setattr(collecting, "inspect", fake_inspect)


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
    assert again.from_cache
    assert again.detections == item.detections


@pytest.mark.usefixtures("silent_inspection")
def test_prepare_from_an_older_cache_entry_sends_an_incomplete_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(2 * MIB))
    prepare(path, cache=cache)
    monkeypatch.setattr(cache_module, "DETECTOR_VERSION", DETECTOR_VERSION + 1)
    monkeypatch.setattr("videx_collector.detection.DETECTOR_VERSION", DETECTOR_VERSION + 1)
    item = prepare(path, cache=cache)
    assert item.from_cache
    assert item.detections is not None and not item.detections.complete
    assert codes(item.detections.items) == ["audio_missing"]
    # Re-reading makes it complete again.
    verified = prepare(path, cache=cache, verify=True)
    assert verified.detections is not None and verified.detections.complete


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
    assert stored.detector_version == DETECTOR_VERSION and stored.detections_complete
    assert [d.code for d in stored.detections] == ["audio_missing", "zero_filled_blocks"]
