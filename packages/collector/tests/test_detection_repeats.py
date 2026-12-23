"""The check for video stored twice in a row (docs/DESIGN.md "Detected issues")."""

import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

from videx_collector.detection.read import Fragments, Gaps, Timeline
from videx_collector.detection.repeats import Repeats, RepeatScan
from videx_collector.inspection import inspect, scan_timeline

FRAME = 100_000
GOP = 20

type Packet = tuple[str, int, bool]


def moving(first: int, count: int) -> list[Packet]:
    """Packets of moving pictures: each has bytes and a size of its own."""
    return [
        (f"murmur3:{n + 1:016x}{0:016x}", 5000 + n, n % GOP == 0)
        for n in range(first, first + count)
    ]


def scanned(packets: Iterable[Packet], times: Iterable[int | None] | None = None) -> Repeats:
    """The scan of ``packets``, with running timestamps, as after a remux, unless given."""
    scan = RepeatScan()
    packets = list(packets)
    running = [1_000_000 + n * FRAME for n in range(len(packets))]
    for packet, at in zip(packets, running if times is None else times, strict=True):
        payload, size, keyframe = packet
        scan.feed(payload, size, at, keyframe)
    return scan.result(1_000_000)


def test_a_segment_written_twice_is_found() -> None:
    whole = moving(0, 200)
    assert scanned(whole) == Repeats()
    segment = moving(40, 40)
    twice = [*moving(0, 80), *segment, *moving(80, 120)]
    assert scanned(twice) == Repeats(1, 4_000_000, 4_000_000)
    # At the start and at the end of the file, and three times over.
    assert scanned([*moving(0, 40), *whole]) == Repeats(1, 0, 4_000_000)
    assert scanned([*whole, *moving(160, 40)]) == Repeats(1, 16_000_000, 4_000_000)
    assert scanned([*moving(0, 80), *segment, *segment]) == Repeats(1, 4_000_000, 4_000_000)


def test_part_of_a_segment_before_the_whole_is_found() -> None:
    torn: Packet = ("murmur3:" + "f" * 32, 17, False)  # Its last packet, cut off.
    packets = [*moving(0, 65), torn, *moving(40, 160)]
    assert scanned(packets) == Repeats(1, 4_000_000, 2_500_000)
    # Too little to tell.
    assert scanned([*moving(0, 45), torn, *moving(40, 160)]) == Repeats()


def test_separate_repeats_are_counted() -> None:
    packets = [*moving(0, 40), *moving(20, 60), *moving(40, 160)]
    assert scanned(packets) == Repeats(2, 2_000_000, 4_000_000)


def test_the_same_video_shown_again_later_is_not_a_repeat() -> None:
    advert = moving(1000, 40)
    packets = [*moving(0, 60), *advert, *moving(60, 60), *advert, *moving(120, 60)]
    assert scanned(packets) == Repeats()


def still(count: int) -> list[Packet]:
    """A still picture from an encoder that gives every keyframe interval the same packets."""
    return [
        (f"murmur3:{n % GOP + 1:016x}{0:016x}", 40 + n % 3 if n % GOP else 9000, n % GOP == 0)
        for n in range(count)
    ]


def test_a_still_picture_is_not_a_repeat_unless_its_timestamps_repeat() -> None:
    packets = still(2 * GOP)
    assert scanned(packets) == Repeats()
    assert scanned(still(20 * GOP)) == Repeats()
    once = [1_000_000 + n * FRAME for n in range(GOP)]
    assert scanned(packets, once * 2) == Repeats(1, 0, 2_000_000)
    # No timestamps at all say nothing.
    assert scanned(packets, [None] * len(packets)) == Repeats()


def test_a_repeat_starting_like_the_still_picture_before_it_is_found() -> None:
    segment = [*still(2 * GOP), *moving(0, 40)]
    assert scanned([*segment, *segment]) == Repeats(1, 0, 8_000_000)


def test_packets_without_a_hash_are_left_out() -> None:
    unhashed = [("", size, keyframe) for _, size, keyframe in moving(0, 40)]
    assert scanned([*unhashed, *unhashed]) == Repeats()


def test_the_timeline_reports_repeats() -> None:
    found = Timeline(Gaps(), Fragments(), repeats=Repeats(1, 4_000_000, 2_000_000))
    assert found.complete and not found.failed
    [detection] = found.detections()
    assert detection.code == "repeated_video"
    assert detection.details == {"repeats": 1, "first_at_us": 4_000_000, "longest_us": 2_000_000}
    # Fragment numbers can stand in for the timestamps, but not for this check.
    numbered = Fragments(fragmented=True, numbered=True)
    assert Timeline(None, numbered).complete
    unfinished = Timeline(None, numbered, repeats=None)
    assert not unfinished.complete and unfinished.failed and unfinished.detections() == []


# ---------------------------------------------------------------- with real FFmpeg


def ffmpeg(*args: str, cwd: Path) -> None:
    command = ["ffmpeg", "-nostdin", "-v", "error", "-y", *args]
    subprocess.run(command, cwd=cwd, check=True)


def repeats_in(path: Path) -> Repeats:
    found = inspect(path)
    timeline = scan_timeline(path, found.technical.container, primary_index=found.primary_index)
    assert timeline.complete and timeline.repeats is not None
    return timeline.repeats


@pytest.mark.ffmpeg
def test_repeats_in_joined_segments_and_their_remux(tmp_path: Path) -> None:
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=duration=12:size=160x120:rate=20",
        "-f", "lavfi", "-i", "sine=duration=12",
        "-c:v", "libx264", "-g", "40", "-c:a", "aac", "-shortest",
        "-hls_time", "2", "-hls_list_size", "0",
        "-hls_segment_filename", "seg%d.ts", "index.m3u8",
        cwd=tmp_path,
    )  # fmt: skip
    segments = [(tmp_path / f"seg{n}.ts").read_bytes() for n in range(6)]
    half = segments[2][: len(segments[2]) // 2]

    def both(name: str, parts: list[bytes]) -> list[Repeats]:
        """What is found in the joined MPEG-TS, and in its remux as by yt-dlp's fixup."""
        joined = tmp_path / f"{name}.ts"
        joined.write_bytes(b"".join(parts))
        ffmpeg(
            "-i", joined.name, "-map", "0", "-c", "copy", "-bsf:a", "aac_adtstoasc",
            f"{name}.mp4", cwd=tmp_path,
        )  # fmt: skip
        return [repeats_in(joined), repeats_in(tmp_path / f"{name}.mp4")]

    assert both("complete", segments) == [Repeats(), Repeats()]
    # Segment 2 is 4 s to 6 s; audio that starts before the video moves it a little.
    for found in both("twice", [*segments[:3], *segments[2:]]):
        assert found.repeats == 1 and 3_900_000 <= found.first_at_us <= 4_200_000
        assert 1_900_000 <= found.longest_us <= 2_100_000
    for found in both("partial", [*segments[:2], half, *segments[2:]]):
        assert found.repeats == 1 and 3_900_000 <= found.first_at_us <= 4_200_000
        assert 500_000 <= found.longest_us <= 1_900_000


@pytest.mark.ffmpeg
def test_a_still_picture_on_real_files_is_not_a_repeat(tmp_path: Path) -> None:
    # Without B-frames and lookahead, x264 encodes a still picture to the same packets again
    # and again; MJPEG does so for every frame.
    source = ["-f", "lavfi", "-i", "color=black:duration=20:size=160x120:rate=20"]
    x264 = ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "20"]
    for name, codec in (("x264.mkv", x264), ("mjpeg.mkv", ["-c:v", "mjpeg"])):
        ffmpeg(*source, *codec, name, cwd=tmp_path)
        assert repeats_in(tmp_path / name) == Repeats()
