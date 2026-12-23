"""The read checks for detected issues (videx_collector.detection.read)."""

import dataclasses
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from videx_collector.detection.read import (
    ZERO_BLOCK,
    Continuity,
    ContinuityLog,
    Fragments,
    Gaps,
    GapScan,
    Reach,
    Timeline,
    ZeroBlocks,
    ZeroScan,
    read_fragments,
)
from videx_collector.hashing import hash_file
from videx_collector.inspection import ScanCancelled, ffprobe, inspect, scan_timeline
from videx_contracts.detections import DetectionInput

MIB = ZERO_BLOCK


def data_block(n: int = 1) -> bytes:
    return (b"\x01" + bytes(MIB - 1)) * n  # No block is all zero: each has a byte set.


def codes(found: list[DetectionInput]) -> list[str]:
    return [d.code for d in found]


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


def test_zero_blocks_inside_padding_do_not_count() -> None:
    scan = ZeroScan()
    scan.feed(0, data_block() + bytes(4 * MIB) + data_block() + bytes(MIB))
    assert scan.end == 7 * MIB
    assert scan.result() == ZeroBlocks(5, MIB)
    # Only blocks wholly inside an area are left out.
    assert scan.result([(100, 4 * MIB - 1)]) == ZeroBlocks(3, 3 * MIB)
    assert scan.result([(100, 5 * MIB), (6 * MIB, 7 * MIB)]) == ZeroBlocks()
    assert ZeroScan().end == 0


def test_hashing_leaves_out_the_padding_of_the_container(tmp_path: Path) -> None:
    path = tmp_path / "reserved.mp4"
    reserved = HEAD + box(b"free", bytes(4 * MIB))
    path.write_bytes(reserved + box(b"mdat", b"\x01" * MIB))
    assert hash_file(path).zero_blocks == ZeroBlocks()
    # Zeros in the media of the same file still count.
    path.write_bytes(reserved + box(b"mdat", b"\x01" * MIB + bytes(3 * MIB)))
    found = hash_file(path).zero_blocks
    assert found is not None and (found.blocks, found.first_offset) == (2, 6 * MIB)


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
    # Only a check that another read could finish has failed.
    assert Timeline(None, None).failed and Timeline(None, Fragments()).failed
    assert not Timeline(Gaps(), Fragments()).failed
    assert not Timeline(None, Fragments(fragmented=True)).failed
    # No tfdt: complete when the numbering can be counted.
    assert Timeline(None, Fragments(fragmented=True, numbered=True)).complete
    assert not Timeline(None, Fragments(fragmented=True)).complete


def test_the_timestamp_scan_does_not_run_without_tfdt(tmp_path: Path) -> None:
    path = fragmented(tmp_path, "untimed.mp4", [1, 2, 3, 5])
    found = scan_timeline(path, "mp4", ffprobe=str(tmp_path / "no-ffprobe"))
    assert found == Timeline(None, read_fragments(path), repeats=None)
    # The numbering stands in for the timestamps, but video stored twice was not looked for.
    assert not found.complete and found.failed
    assert codes(found.detections()) == ["missing_fragments"]
    # Only ISO BMFF files are walked.
    assert scan_timeline(path, "matroska", ffprobe=str(tmp_path / "no-ffprobe")) == Timeline(
        None, Fragments(), repeats=None
    )
    with pytest.raises(ScanCancelled):
        scan_timeline(path, "mp4", cancelled=lambda: True)


# ---------------------------------------------------------------- a scan that stops early


def test_a_scan_that_leaves_much_of_the_file_unread_stopped_early() -> None:
    reach = Reach()
    reach.feed(0, 1000, 10 * SECOND)
    reach.feed(50 * MIB, 1000, 160 * SECOND)
    reach.feed(None, 1000, None)
    # 150 s of 300, and half the file unread.
    assert reach.stopped_early(100 * MIB, 300 * SECOND)
    # A cut-off file is read to its end, but for a last packet that is not whole.
    assert not reach.stopped_early(50 * MIB + 5000, 300 * SECOND)
    # All of the duration: what is left holds no packets, such as an index.
    assert not reach.stopped_early(100 * MIB, 151 * SECOND)
    assert not reach.stopped_early(100 * MIB, None)
    # A last packet as large as those before it can be missing part.
    reach.feed(50 * MIB, 4 * MIB, 160 * SECOND)
    assert not reach.stopped_early(60 * MIB, 300 * SECOND)
    # Without packet positions there is nothing to go by.
    unplaced = Reach()
    unplaced.feed(None, 1000, 0)
    assert not unplaced.stopped_early(100 * MIB, 300 * SECOND)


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
    assert scan_timeline(broken, None) == Timeline(None, Fragments(), repeats=None)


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
def test_room_reserved_for_an_index_is_not_an_unfinished_download(tmp_path: Path) -> None:
    source = joined(segmented(tmp_path), [0, 1, 2, 3, 4, 5], "source.mp4")
    for name, option in (("a.mp4", "-moov_size"), ("a.mkv", "-reserve_index_space")):
        path = tmp_path / name
        args = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-c", "copy"]
        subprocess.run([*args, option, str(4 * MIB), str(path)], check=True)
        assert path.read_bytes().count(bytes(2 * MIB)) == 1  # The room is there, and empty.
        assert hash_file(path).zero_blocks == ZeroBlocks(), name


def damaged_ts(tmp_path: Path) -> tuple[Path, Path]:
    """A 60 s MPEG-TS file, and a copy with 1 MiB in the middle zeroed."""
    whole = tmp_path / "whole.ts"
    args = [
        "ffmpeg", "-nostdin", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=60:size=320x240:rate=10",
        "-f", "lavfi", "-i", "sine=duration=60",
        "-c:v", "libx264", "-preset", "ultrafast", "-qp", "5", "-g", "20", "-c:a", "aac",
        str(whole),
    ]  # fmt: skip
    subprocess.run(args, check=True)
    data = bytearray(whole.read_bytes())
    assert len(data) > 5 * MIB
    middle = len(data) // 2
    data[middle : middle + MIB] = bytes(MIB)
    damaged = tmp_path / "damaged.ts"
    damaged.write_bytes(data)
    return whole, damaged


def scanned_as_inspected(path: Path) -> Timeline:
    found = inspect(path)
    technical = found.technical
    return scan_timeline(
        path,
        technical.container,
        primary_index=found.primary_index,
        declared_us=technical.duration_us,
    )


@pytest.mark.ffmpeg
def test_the_scan_goes_on_past_damage_in_mpegts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole, damaged = damaged_ts(tmp_path)
    intact, found = scanned_as_inspected(whole), scanned_as_inspected(damaged)
    assert intact.complete and intact.detections() == []
    assert found.complete and "timestamp_gaps" in codes(found.detections())
    assert intact.video_bytes is not None and found.video_bytes is not None
    # All but about the zeroed MiB.
    assert 0 < intact.video_bytes - found.video_bytes < 1.5 * MIB
    # With ffprobe's own limit the scan ends at the damage, exit code 0. That is no result.
    monkeypatch.setattr(ffprobe, "MPEGTS_INPUT", ())
    stopped = scanned_as_inspected(damaged)
    assert stopped.gaps is None and stopped.video_bytes is None
    assert stopped.failed and not stopped.complete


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


@pytest.mark.ffmpeg
def test_video_stream_size_survives_a_remux(tmp_path: Path) -> None:
    source = joined(segmented(tmp_path), [0, 1, 2, 3, 4, 5], "source.mp4")

    def measured(path: Path) -> int | None:
        found = inspect(path)
        container = found.technical.container
        return scan_timeline(path, container, primary_index=found.primary_index).video_bytes

    def copy(name: str, *args: str) -> Path:
        out = tmp_path / name
        command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), *args, str(out)]
        subprocess.run(command, check=True)
        return out

    size = measured(source)
    assert size is not None and 0 < size < source.stat().st_size
    assert measured(copy("remux.mkv", "-c", "copy")) == size
    assert measured(copy("silent.mkv", "-an", "-c", "copy")) == size
    # The audio first: the stream is found by its index, not its position.
    swapped = copy("swapped.mp4", "-map", "0:a", "-map", "0:v", "-c", "copy")
    assert inspect(swapped).primary_index == 1
    assert measured(swapped) == size
    assert measured(copy("encode.mp4", "-c:v", "libx264", "-crf", "35", "-c:a", "copy")) != size
    # An unfinished or failed scan gives no size.
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video" * 100)
    assert scan_timeline(broken, None, primary_index=0).video_bytes is None
