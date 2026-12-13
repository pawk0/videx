"""Detected issues in the collector (docs/DESIGN.md "Detected issues")."""

import dataclasses
import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Sequence
from contextlib import closing, suppress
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
    Continuity,
    ContinuityLog,
    Fragments,
    Gaps,
    GapScan,
    Timeline,
    ZeroBlocks,
    ZeroScan,
    detection_set,
    probe_detections,
    read_fragments,
    stream_ends,
)
from videx_collector.hashing import hash_file
from videx_collector.inspection import Inspection, ScanCancelled, inspect, scan_timeline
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
    gapped = Gaps(1, 4_000_000, 2_000_000, True, 0)
    assert detection_set(None, None, None) is None
    full = detection_set(zero, silent, Timeline(gapped, Fragments()))
    assert full is not None and full.complete and full.detector_version == DETECTOR_VERSION
    assert codes(full.items) == ["audio_missing", "timestamp_gaps", "zero_filled_blocks"]
    no_gap_scan = detection_set(zero, silent, None)
    assert no_gap_scan is not None and not no_gap_scan.complete
    assert codes(no_gap_scan.items) == ["audio_missing", "zero_filled_blocks"]
    for timeline in (Timeline(), Timeline(Gaps(), None), Timeline(None, Fragments())):
        incomplete = detection_set(zero, silent, timeline)
        assert incomplete is not None and not incomplete.complete
    partial = detection_set(None, silent, Timeline(Gaps(), Fragments()))
    assert partial is not None and not partial.complete
    unread = detection_set(ZeroBlocks(), None, None)
    assert unread is not None and not unread.complete and unread.items == []


# ---------------------------------------------------------------- timestamp gaps

SECOND = 1_000_000


def feed_steady(
    scan: GapScan, stream: int, start: int, end: int, step: int, offset: int = 0
) -> None:
    for at in range(start, end, step):
        scan.feed(stream, at + offset, at)


def test_a_jump_in_every_stream_is_one_gap() -> None:
    scan = GapScan()
    for stream, step in ((0, 40_000), (1, 21_333)):
        feed_steady(scan, stream, 0, 4 * SECOND, step)
        feed_steady(scan, stream, 6 * SECOND, 12 * SECOND, step)
    result = scan.result()
    assert (result.gaps, result.in_all_streams, result.backward_jumps) == (1, True, 0)
    # Each stream's gap starts one median step after its last packet (video: 3.96 s + 40 ms,
    # audio: 3.989271 s + 21.333 ms); the earliest wins.
    assert result.first_at_us == 4 * SECOND
    assert result.longest_us == 2 * SECOND
    assert result.detection() == DetectionInput(
        code="timestamp_gaps",
        details={
            "gaps": 1,
            "first_at_us": result.first_at_us,
            "longest_us": result.longest_us,
            "in_all_streams": True,
            "backward_jumps": 0,
        },
    )


def test_positions_count_from_the_earliest_timestamp_and_bframes_are_sorted() -> None:
    scan = GapScan()
    # Decode order with B-frames: pts runs 0, 120, 40, 80, ... ahead of a 10 s start time.
    start = 10 * SECOND
    for block in range(0, 100):
        base = start + block * 160_000
        for pts in (0, 120_000, 40_000, 80_000):
            scan.feed(0, base + pts, None)
    for block in range(150, 200):
        for pts in (0, 120_000, 40_000, 80_000):
            scan.feed(0, start + block * 160_000 + pts, None)
    result = scan.result()
    assert result.gaps == 1
    assert result.first_at_us == 99 * 160_000 + 120_000 + 40_000
    assert result.longest_us == 150 * 160_000 - result.first_at_us


def test_small_or_usual_steps_are_not_gaps() -> None:
    scan = GapScan()
    feed_steady(scan, 0, 0, 60 * SECOND, 2 * SECOND)  # A slideshow: every step is 2 s.
    feed_steady(scan, 1, 0, 3 * SECOND, 40_000)
    feed_steady(scan, 1, 3 * SECOND + 900_000, 9 * SECOND, 40_000)  # Under 1 s.
    feed_steady(scan, 2, 0, 3 * SECOND, 200_000)
    feed_steady(scan, 2, 4_800_000, 9 * SECOND, 200_000)  # Under 10 median steps.
    assert scan.result() == Gaps()


def test_a_jump_in_some_streams_and_backward_jumps_are_reported() -> None:
    scan = GapScan()
    feed_steady(scan, 0, 0, 2 * SECOND, 40_000)
    feed_steady(scan, 0, 5 * SECOND, 8 * SECOND, 40_000)
    feed_steady(scan, 0, 1 * SECOND, 3 * SECOND, 40_000)  # dts falls back 7 s.
    feed_steady(scan, 1, 0, 8 * SECOND, 20_000)
    scan.feed(2, 0, 0)  # Too few packets to check: not counted against in_all_streams.
    scan.feed(2, 50 * SECOND, 50 * SECOND)
    result = scan.result()
    assert result.gaps >= 1 and not result.in_all_streams and result.backward_jumps == 1


def test_separate_gaps_are_counted() -> None:
    scan = GapScan()
    feed_steady(scan, 0, 0, 2 * SECOND, 40_000)
    feed_steady(scan, 0, 4 * SECOND, 6 * SECOND, 40_000)
    feed_steady(scan, 0, 9 * SECOND, 12 * SECOND, 40_000)
    result = scan.result()
    assert (result.gaps, result.first_at_us) == (2, 2 * SECOND)
    assert result.longest_us == 9 * SECOND - (6 * SECOND - 40_000 + 40_000)


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def full_box(kind: bytes, payload: bytes) -> bytes:
    return box(kind, bytes(4) + payload)  # version and flags


def fragment(sequence: int | None, tfdt: bool) -> bytes:
    traf = full_box(b"tfhd", (1).to_bytes(4, "big"))
    if tfdt:
        traf += full_box(b"tfdt", ((sequence or 0) * 90_000).to_bytes(4, "big"))
    mfhd = b"" if sequence is None else full_box(b"mfhd", sequence.to_bytes(4, "big"))
    moof = box(b"moof", mfhd + box(b"traf", traf))
    return moof + box(b"mdat", bytes(64))


HEAD = box(b"ftyp", b"iso5" + bytes(4)) + box(b"moov", box(b"mvhd", bytes(100)))
FRAGMENT_SIZE = len(fragment(1, False))


def fragmented(
    tmp_path: Path, name: str, numbers: Sequence[int | None], tfdt: bool = False
) -> Path:
    path = tmp_path / name
    path.write_bytes(HEAD + b"".join(fragment(n, tfdt) for n in numbers))
    return path


def test_the_fragment_walk_finds_holes_in_the_numbering(tmp_path: Path) -> None:
    plain = tmp_path / "plain.mp4"
    plain.write_bytes(HEAD + box(b"mdat", bytes(100)))
    assert read_fragments(plain) == Fragments()
    timed = read_fragments(fragmented(tmp_path, "timed.mp4", [1, 2, 3], tfdt=True))
    assert timed == Fragments(fragmented=True, timed=True, numbered=True)
    assert not timed.hides_gaps
    found = read_fragments(fragmented(tmp_path, "hole.mp4", [1, 2, 5, 6]))
    assert found.hides_gaps and found.numbered
    # Fragments 3 and 4 are missing; fragment 5 is the third in the file.
    assert (found.missing, found.holes) == (2, 1)
    assert found.first_offset == len(HEAD) + 2 * FRAGMENT_SIZE
    detection = found.detection()
    assert detection is not None and detection.code == "missing_fragments"
    assert detection.details == {"missing": 2, "holes": 1, "first_offset": found.first_offset}


def test_fragment_numbers_may_count_by_more_than_one(tmp_path: Path) -> None:
    found = read_fragments(fragmented(tmp_path, "by-two.mp4", [2, 4, 8, 10, 16, 18, 20]))
    assert (found.missing, found.holes) == (3, 2)
    assert found.first_offset == len(HEAD) + 2 * FRAGMENT_SIZE
    # A step that is not a whole number of usual steps is the packager's, not a hole.
    odd = read_fragments(fragmented(tmp_path, "odd.mp4", [2, 4, 7, 9, 11]))
    assert odd.numbered and odd.missing == 0


def test_unusable_numbering_is_not_counted(tmp_path: Path) -> None:
    for name, numbers in (
        ("repeated.mp4", [1, 2, 2, 5]),
        ("falling.mp4", [5, 4, 9]),
        ("unnumbered.mp4", [1, None, 4]),
        ("single.mp4", [7]),
    ):
        found = read_fragments(fragmented(tmp_path, name, numbers))
        assert found == Fragments(fragmented=True), name
        assert found.hides_gaps and found.detection() is None
    damaged = tmp_path / "damaged.mp4"
    numbered = b"".join(fragment(n, False) for n in (1, 2, 3, 5))
    damaged.write_bytes(HEAD + numbered + b"\x00\x00\x00\x02junk")
    assert read_fragments(damaged).missing == 1


def test_the_timeline_reports_holes_the_timestamps_cannot_contradict() -> None:
    hole = Fragments(fragmented=True, timed=True, numbered=True, missing=1, holes=1)
    gapped = Gaps(1, 4_000_000, 2_000_000, True, 0)
    # Timestamps that run on across a hole in the numbering: the packager's numbering.
    assert Timeline(Gaps(), hole).detections() == []
    assert codes(Timeline(gapped, hole).detections()) == ["timestamp_gaps", "missing_fragments"]
    # The timestamp scan failed, or the fragments have no tfdt: the numbering stands alone.
    assert codes(Timeline(None, hole).detections()) == ["missing_fragments"]
    untimed = dataclasses.replace(hole, timed=False)
    assert codes(Timeline(None, untimed).detections()) == ["missing_fragments"]


def test_fragment_numbers_complete_the_timeline_only_where_timestamps_cannot() -> None:
    assert Timeline(Gaps(), Fragments()).complete
    assert not Timeline(Gaps(), None).complete
    assert not Timeline(None, None).complete
    # The timestamp scan failed on a file it could have checked.
    assert not Timeline(None, Fragments()).complete
    assert not Timeline(None, Fragments(fragmented=True, timed=True, numbered=True)).complete
    # No tfdt: complete when the numbering can be counted.
    assert Timeline(None, Fragments(fragmented=True, numbered=True)).complete
    assert not Timeline(None, Fragments(fragmented=True)).complete


def test_the_timestamp_scan_does_not_run_without_tfdt(tmp_path: Path) -> None:
    path = fragmented(tmp_path, "untimed.mp4", [1, 2, 3, 5])
    found = scan_timeline(path, "mp4", ffprobe=str(tmp_path / "no-ffprobe"))
    assert found == Timeline(None, read_fragments(path))
    assert found.complete and codes(found.detections()) == ["missing_fragments"]
    # Only ISO BMFF files are walked.
    assert scan_timeline(path, "matroska", ffprobe=str(tmp_path / "no-ffprobe")) == Timeline(
        None, Fragments()
    )
    with pytest.raises(ScanCancelled):
        scan_timeline(path, "mp4", cancelled=lambda: True)


# ---------------------------------------------------------------- MPEG-TS continuity


def log_lines(*lines: str) -> ContinuityLog:
    log = ContinuityLog()
    for line in lines:
        log.feed(f"[mpegts @ 0x55] {line}\n".encode())
    return log


def test_breaks_logged_while_probing_are_not_counted_twice() -> None:
    lost_segment = [
        "Continuity check failed for pid 0 expected 2 got 3",
        "Continuity check failed for pid 256 expected 4 got 3",
        "Packet corrupt (stream = 0, dts = 477000).",
        "Continuity check failed for pid 257 expected 1 got 4",
    ]
    log = log_lines(
        *lost_segment,
        "After avformat_find_stream_info() pos: 0 bytes read:240996 seeks:2 frames:273",
        *lost_segment,
        "Continuity check failed for pid 256 expected 9 got 12",
    )
    # pid 256 broke twice after probing; every pid once at the lost segment.
    assert log.breaks() == 2
    # Without the line that ends probing, everything counts.
    assert log_lines(*lost_segment, *lost_segment).breaks() == 2
    assert log_lines("Packet corrupt (stream = 0, dts = 477000).").breaks() == 0


def test_continuity_details() -> None:
    assert Continuity().detection() is None
    placed = Continuity(2, 3_800_000).detection()
    assert placed is not None and placed.code == "continuity_breaks"
    assert placed.details == {"breaks": 2, "first_at_us": 3_800_000}
    unplaced = Continuity(1).detection()
    assert unplaced is not None and unplaced.details == {"breaks": 1}


def test_the_first_corrupt_packet_is_placed_like_the_gaps() -> None:
    scan = GapScan()
    feed_steady(scan, 0, 2 * SECOND, 4 * SECOND, 100_000)
    assert scan.first_corrupt_us() is None
    scan.feed(0, 6 * SECOND, 6 * SECOND, corrupt=True)
    scan.feed(0, 7 * SECOND, 7 * SECOND, corrupt=True)  # Only the first counts.
    assert scan.first_corrupt_us() == 4 * SECOND


def test_continuity_breaks_need_a_gap_or_a_failed_timestamp_scan() -> None:
    broken = Continuity(1, 4_000_000)
    gapped = Gaps(1, 4_000_000, 2_000_000, True, 0)
    # Counters that break while the timestamps run on: maybe a packager restarting them.
    assert Timeline(Gaps(), Fragments(), broken).detections() == []
    found = Timeline(gapped, Fragments(), broken).detections()
    assert codes(found) == ["timestamp_gaps", "continuity_breaks"]
    # The scan failed after logging the break: the break stands alone, and the set stays
    # incomplete.
    failed = Timeline(None, Fragments(), broken)
    assert codes(failed.detections()) == ["continuity_breaks"] and not failed.complete


# ---------------------------------------------------------------- with real FFmpeg


def clip(path: Path, audio_seconds: int | None) -> Path:
    """A 12 s H.264 clip with ``audio_seconds`` of AAC audio, or none."""
    args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"]
    args.append("testsrc=size=160x120:rate=25:duration=12")
    if audio_seconds is not None:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={audio_seconds}"]
    args += ["-c:v", "libx264", "-preset", "ultrafast"]
    if audio_seconds is not None:
        args += ["-c:a", "aac"]
    subprocess.run([*args, str(path)], check=True)
    return path


@pytest.mark.ffmpeg
def test_checks_on_real_files(tmp_path: Path) -> None:
    def make(name: str, audio_seconds: int | None) -> Path:
        return clip(tmp_path / name, audio_seconds)

    def check(path: Path, expected: list[str]) -> None:
        result = inspect(path)
        assert result.detections is not None
        found = list(result.detections)
        assert codes(found) == expected, explain(path, found)

    full = make("full.mkv", 12)
    check(full, [])
    cut = tmp_path / "cut.mkv"
    cut.write_bytes(full.read_bytes()[: full.stat().st_size * 6 // 10])
    check(cut, ["truncated"])
    check(make("silent.mp4", None), ["audio_missing"])
    check(make("short-audio.mkv", 5), ["audio_video_length_mismatch"])


@pytest.mark.ffmpeg
def test_length_checks_read_to_the_end_where_ffprobe_memory_is_not_zeroed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ffprobe reads the unset end fields of a read interval without an end (TAIL_READ_END_S). On
    # Windows they hold what the heap left, and the tail read stopped at a random packet. glibc
    # fills new memory with the complement of MALLOC_PERTURB_, and with 1 such a read lists no
    # packet at all, so Linux sees it every time; elsewhere the variable does nothing.
    path = clip(tmp_path / "short-audio.mkv", 5)
    monkeypatch.setenv("MALLOC_PERTURB_", "1")
    result = inspect(path)
    assert result.detections is not None
    found = list(result.detections)
    assert codes(found) == ["audio_video_length_mismatch"], explain(path, found)


def explain(path: Path, found: Sequence[DetectionInput]) -> str:
    """The failure message of a check on a real file: what it found, what a second inspection
    finds, and what ffprobe reads in the whole file now, so that a failure that does not repeat
    still shows whether the file or the read of it was wrong."""
    again = inspect(path).detections
    entries = (
        "format=duration,start_time:stream=index,codec_type:stream_tags=DURATION"
        ":packet=stream_index,pts_time,duration_time,pos"
    )
    args = ["ffprobe", "-v", "error", "-print_format", "json", "-show_entries", entries, str(path)]
    probe = subprocess.run(args, capture_output=True, text=True, check=False)
    data: dict[str, Any] = {}
    with suppress(ValueError):
        data = json.loads(probe.stdout)
    packets: dict[object, list[dict[str, Any]]] = {}
    listed: list[dict[str, Any]] = data.get("packets", [])
    for packet in listed:
        packets.setdefault(packet.get("stream_index"), []).append(packet)
    lines = [
        f"{path.name}, {path.stat().st_size} bytes",
        f"found: {[(d.code, d.details) for d in found]}",
        f"inspected again: {None if again is None else [(d.code, d.details) for d in again]}",
        f"ffprobe exit {probe.returncode}, stderr: {probe.stderr.strip()!r}",
        f"format: {data.get('format')}",
        f"streams: {data.get('streams')}",
    ]
    for index, listed in sorted(packets.items(), key=str):
        lines.append(f"stream {index}: {len(listed)} packets, last {listed[-3:]}")
    return "\n".join(lines)


def segmented(tmp_path: Path) -> Path:
    """An HLS stream of six 2 s MPEG-TS segments, as a downloader fetches it."""
    folder = tmp_path / "hls"
    folder.mkdir()
    args = [
        "ffmpeg", "-nostdin", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=12:size=160x120:rate=10",
        "-f", "lavfi", "-i", "sine=duration=12",
        "-c:v", "libx264", "-g", "20", "-c:a", "aac", "-shortest",
        "-hls_time", "2", "-hls_list_size", "0",
        "-hls_segment_filename", "seg%d.ts", "index.m3u8",
    ]  # fmt: skip
    subprocess.run(args, cwd=folder, check=True)
    return folder


def joined(folder: Path, segments: list[int], name: str) -> Path:
    """The segments joined as raw bytes, then remuxed like yt-dlp's MPEG-TS fixup."""
    ts = folder / f"{name}.ts"
    ts.write_bytes(b"".join((folder / f"seg{i}.ts").read_bytes() for i in segments))
    out = folder / name
    args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(ts), "-map", "0", "-c", "copy"]
    if name.endswith(".mp4"):
        args += ["-bsf:a", "aac_adtstoasc"]
    subprocess.run([*args, str(out)], check=True)
    return out


@pytest.mark.ffmpeg
def test_gap_scan_on_real_files(tmp_path: Path) -> None:
    folder = segmented(tmp_path)
    complete = joined(folder, [0, 1, 2, 3, 4, 5], "complete.mp4")
    assert scan_timeline(complete, "mp4") == Timeline(Gaps(), Fragments())
    for name in ("gap.mp4", "gap.mkv"):
        path = joined(folder, [0, 1, 3, 4, 5], name)
        found = scan_timeline(path, inspect(path).technical.container).gaps
        assert found is not None and found.gaps == 1 and found.in_all_streams
        # Segment 2 (4 s to 6 s) is missing; the audio frames around it blur the edges.
        assert 3_700_000 <= found.first_at_us <= 4_100_000
        assert 1_900_000 <= found.longest_us <= 2_300_000
    # A file ffprobe cannot read makes no claim.
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video" * 100)
    assert scan_timeline(broken, None) == Timeline(None, Fragments())


@pytest.mark.ffmpeg
def test_continuity_breaks_on_real_files(tmp_path: Path) -> None:
    folder = segmented(tmp_path)

    def raw(segments: list[int], name: str) -> Timeline:
        """The segments joined as raw bytes and kept as MPEG-TS, without a fixup."""
        path = folder / name
        path.write_bytes(b"".join((folder / f"seg{i}.ts").read_bytes() for i in segments))
        container = inspect(path).technical.container
        assert container == "mpegts"
        return scan_timeline(path, container)

    assert raw([0, 1, 2, 3, 4, 5], "complete.ts") == Timeline(Gaps(), Fragments(), Continuity())
    gap = raw([0, 1, 3, 4, 5], "gap.ts")
    assert codes(gap.detections()) == ["timestamp_gaps", "continuity_breaks"]
    assert gap.continuity.breaks == 1 and gap.continuity.first_at_us is not None
    # Segment 2 (4 s to 6 s) is missing; the first corrupt packet is the one after it.
    assert 3_700_000 <= gap.continuity.first_at_us <= 4_100_000
    # A remux to another container drops the counters.
    remuxed = joined(folder, [0, 1, 3, 4, 5], "gap.mkv")
    assert scan_timeline(remuxed, "matroska").continuity == Continuity()


@pytest.mark.ffmpeg
def test_gap_scan_reports_progress_and_can_be_cancelled(tmp_path: Path) -> None:
    path = joined(segmented(tmp_path), [0, 1, 2, 3, 4, 5], "complete.mkv")
    reached: list[int] = []
    assert scan_timeline(path, "matroska", progress=reached.append) == Timeline(Gaps(), Fragments())
    assert reached and reached[-1] == path.stat().st_size
    with pytest.raises(ScanCancelled):
        scan_timeline(path, "matroska", cancelled=lambda: True)


def dash(tmp_path: Path) -> bytes:
    """A fragmented MP4 of six 2 s fragments, as DASH serves it, with ``tfdt`` boxes."""
    path = tmp_path / "dash.mp4"
    args = [
        "ffmpeg", "-nostdin", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=12:size=160x120:rate=10",
        "-c:v", "libx264", "-g", "20", "-keyint_min", "20", "-sc_threshold", "0",
        "-movflags", "+dash", "-frag_duration", "2000000", str(path),
    ]  # fmt: skip
    subprocess.run(args, check=True)
    return path.read_bytes()


def without_fragments(data: bytes, drop: set[int]) -> bytes:
    """The file without the ``moof`` and ``mdat`` of the fragments in ``drop`` (from 0), as a
    downloader joins the fragments it fetched."""
    out = bytearray()
    index, pos = -1, 0
    while pos < len(data):
        size, kind = int.from_bytes(data[pos : pos + 4], "big"), data[pos + 4 : pos + 8]
        if kind == b"moof":
            index += 1
        if not (index in drop and kind in (b"moof", b"mdat")):
            out += data[pos : pos + size]
        pos += size
    return bytes(out)


@pytest.mark.ffmpeg
def test_missing_fragments_on_real_files(tmp_path: Path) -> None:
    data = dash(tmp_path)

    def scanned(name: str, content: bytes) -> Timeline:
        path = tmp_path / name
        path.write_bytes(content)
        return scan_timeline(path, inspect(path).technical.container)

    complete = scanned("complete.mp4", without_fragments(data, set()))
    assert complete.complete and complete.detections() == []
    assert complete.fragments is not None and complete.fragments.numbered
    gap = scanned("gap.mp4", without_fragments(data, {2}))
    assert gap.complete and codes(gap.detections()) == ["timestamp_gaps", "missing_fragments"]
    assert gap.fragments is not None and gap.fragments.missing == 1
    # Without tfdt (renamed to a box players skip) the timestamps close up over the hole, and
    # only the numbering shows it.
    untimed = scanned("untimed.mp4", without_fragments(data, {2}).replace(b"tfdt", b"free"))
    assert untimed.gaps is None and untimed.complete
    assert codes(untimed.detections()) == ["missing_fragments"]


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
        ),
        DETECTOR_VERSION,
    )
    cache.store(path, entry)
    assert cache.lookup(path) == entry
    unnumbered = dataclasses.replace(entry, timeline=Timeline(None, Fragments(fragmented=True)))
    cache.store(path, unnumbered)
    assert cache.lookup(path) == unnumbered
    unscanned = CachedFile(hashed.fingerprint, hashed.snapshot, time.time_ns(), None, None, None)
    cache.store(path, unscanned)
    assert cache.lookup(path) == unscanned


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
            Timeline(Gaps(), Fragments()),
        ),
    )
    monkeypatch.setattr(cache_module, "DETECTOR_VERSION", DETECTOR_VERSION + 1)
    found = cache.lookup(path)
    assert found is not None
    assert found.fingerprint == hashed.fingerprint
    assert found.inspection is None and found.zero_blocks is None and found.timeline is None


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
        full_read_version=DETECTOR_VERSION,
    )
    cache.store(path, entry)
    assert cache.lookup(path) == entry


def test_an_upgraded_cache_keeps_the_version_of_each_files_last_read(tmp_path: Path) -> None:
    database = tmp_path / "cache.sqlite3"
    cache = HashCache(database)
    read, spared = (old_file(tmp_path / n, data_block()) for n in ("read.mkv", "spared.mkv"))
    for path in (read, spared):
        hashed = hash_file(path)
        zeros = hashed.zero_blocks if path is read else None
        cache.store(
            path, CachedFile(hashed.fingerprint, hashed.snapshot, time.time_ns(), None, zeros)
        )
    # As a cache from before the column: one version for every check.
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("ALTER TABLE files DROP COLUMN full_read_detector_version")
        conn.execute("UPDATE files SET detector_version = ?", (DETECTOR_VERSION,))
    upgraded = HashCache(database)
    _ = upgraded.lookup(read)  # The first connection upgrades the cache.
    assert sorted(versions(upgraded), key=lambda v: v[1] is None) == [
        (DETECTOR_VERSION, DETECTOR_VERSION),
        (DETECTOR_VERSION, None),
    ]
    found = upgraded.lookup(read)
    assert found is not None and found.full_read_current
    found = upgraded.lookup(spared)
    assert found is not None and not found.full_read_current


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
    assert item.needs_read and collecting.NEEDS_READ_WARNING in item.warnings
    # Re-reading makes it complete again.
    verified = prepare(path, cache=cache, verify=True)
    assert verified.detections is not None and verified.detections.complete
    assert not verified.needs_read and collecting.NEEDS_READ_WARNING not in verified.warnings
    # And the cache then remembers every check.
    again = prepare(path, cache=cache)
    assert again.from_cache and not again.needs_read


@pytest.mark.usefixtures("silent_inspection")
def test_read_outdated_reads_only_files_read_under_an_older_detector_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = old_file(tmp_path / "a.mkv", data_block() + bytes(2 * MIB))
    prepare(path, cache=cache)
    # Read under the current version: the cache is used.
    current = prepare(path, cache=cache, read_outdated=True)
    assert current.from_cache and not current.needs_read
    monkeypatch.setattr(cache_module, "DETECTOR_VERSION", DETECTOR_VERSION + 1)
    monkeypatch.setattr("videx_collector.detection.DETECTOR_VERSION", DETECTOR_VERSION + 1)
    # Without the option, a collection from the cache runs the ffprobe checks under the new
    # version, but the cache still records the last read under the old one.
    spared = prepare(path, cache=cache)
    assert spared.from_cache and spared.needs_read
    assert versions(cache) == [(DETECTOR_VERSION + 1, DETECTOR_VERSION)]
    found = cache.lookup(path)
    assert found is not None and found.inspection is not None and not found.full_read_current
    item = prepare(path, cache=cache, read_outdated=True)
    assert not item.from_cache and not item.needs_read
    assert item.detections is not None and item.detections.complete
    assert versions(cache) == [(DETECTOR_VERSION + 1, DETECTOR_VERSION + 1)]
    again = prepare(path, cache=cache, read_outdated=True)
    assert again.from_cache and not again.needs_read


def versions(cache: HashCache) -> list[tuple[int | None, int | None]]:
    """Each cache row's ``detector_version`` and ``full_read_detector_version``."""
    with closing(sqlite3.connect(cache.path)) as conn:
        return conn.execute(
            "SELECT detector_version, full_read_detector_version FROM files"
        ).fetchall()


def test_the_note_counts_files_that_need_a_read() -> None:
    assert collecting.needs_read_note(0) == ""
    assert collecting.needs_read_note(1).startswith("1 file was not read again,")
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
    # The cache remembers that the scan did not run.
    again = prepare(path, cache=cache)
    assert again.from_cache and again.detections == item.detections


@pytest.mark.usefixtures("silent_inspection")
def test_prepare_reports_gaps_and_splits_progress_between_the_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Gaps(1, 4_000_000, 2_000_000, True, 0)

    def scan(
        path: Path,
        container: str | None,
        ffprobe: str | None,
        progress: Any,
        cancelled: Any,
    ) -> Timeline:
        del path, container, ffprobe, cancelled
        progress(0)
        progress(size)
        return Timeline(found, Fragments())

    monkeypatch.setattr(collecting, "scan_timeline", scan)

    def found_ffprobe(_configured: str | None) -> str:
        return "ffprobe"

    monkeypatch.setattr(collecting, "find_ffprobe", found_ffprobe)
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

    def found_ffprobe(_configured: str | None) -> str:
        return "ffprobe"

    monkeypatch.setattr(collecting, "find_ffprobe", found_ffprobe)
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
    assert stored.detector_version == DETECTOR_VERSION and stored.detections_complete
    assert [d.code for d in stored.detections] == ["audio_missing", "zero_filled_blocks"]
