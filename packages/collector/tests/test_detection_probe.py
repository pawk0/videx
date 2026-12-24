"""The probe checks for detected issues (videx_collector.detection.probe)."""

import json
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from videx_collector.detection.probe import probe_detections, stream_ends
from videx_collector.inspection import InspectionError, UnreadableFile, inspect
from videx_contracts.detections import DetectionInput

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


def test_another_stream_that_reaches_the_end_rules_out_a_cut() -> None:
    # The audio runs on: only the lengths differ.
    longer = [packet(0, "49.960000"), packet(1, "59.980000", "0.020000")]
    found = probe_detections(probe(VIDEO, AUDIO), 0, 60_000_000, longer, None)
    assert codes(found) == ["audio_video_length_mismatch"]
    # So does a subtitle, which has no check of its own.
    subtitle = {"index": 2, "codec_type": "subtitle"}
    ended = [packet(0, "49.960000"), packet(1, "49.980000", "0.020000")]
    streams = probe(VIDEO, AUDIO, subtitle)
    late = [*ended, packet(2, "59", "1")]
    assert probe_detections(streams, 0, 60_000_000, late, None) == []
    # But not one stored before the cut that stays on screen until after it.
    early = [*ended, packet(2, "45", "15")]
    assert codes(probe_detections(streams, 0, 60_000_000, early, None)) == ["truncated"]


@pytest.mark.parametrize(
    "said",
    [
        {"tags": {"DURATION": "00:00:50.000000000"}},
        {"tags": {"DURATION-eng": "00:00:50.000000000"}},
        {"start_time": "0.000000", "duration": "50.000000"},
        {"start_time": "10.000000", "duration": "40.000000"},  # Starts late.
    ],
)
def test_the_video_is_compared_with_its_own_length(said: dict[str, Any]) -> None:
    # The file's duration is that of a subtitle shown long before the part that was read.
    video = {**VIDEO, **said}
    whole = [packet(0, "49.960000"), packet(1, "49.980000", "0.020000")]
    assert probe_detections(probe(video, AUDIO), 0, 100_000_000, whole, None) == []
    cut = [packet(0, "44.960000"), packet(1, "44.980000", "0.020000")]
    assert probe_detections(probe(video, AUDIO), 0, 100_000_000, cut, None) == [
        DetectionInput(
            code="truncated", details={"declared_us": 50_000_000, "ends_at_us": 45_000_000}
        )
    ]


def test_an_unusable_stream_length_leaves_the_files() -> None:
    cut = [packet(0, "44.960000"), packet(1, "44.980000", "0.020000")]
    for said in (
        {"tags": {"DURATION": "soon"}},
        {"tags": {"DURATION": "0:x:1"}},
        {"tags": {"DURATION": "00:00:00.000000000"}},
        {"duration": "N/A"},
        {"duration": "900.000000"},  # More than the whole file.
    ):
        (found,) = probe_detections(probe({**VIDEO, **said}, AUDIO), 0, 60_000_000, cut, None)
        assert found.details == {"declared_us": 60_000_000, "ends_at_us": 45_000_000}


def test_matroska_durations_count_from_zero() -> None:
    data = probe(VIDEO, AUDIO, start="36000.000000")
    data["format"]["format_name"] = "matroska,webm"
    packets = [packet(0, "36059.960000"), packet(1, "36059.980000", "0.020000")]
    assert probe_detections(data, 0, 36_060_000_000, packets, None) == []
    # Unless the duration is shorter than the start time, so it cannot.
    assert probe_detections(data, 0, 60_000_000, packets, None) == []
    (cut,) = probe_detections(data, 0, 36_090_000_000, packets, None)
    assert cut.details == {"declared_us": 36_090_000_000, "ends_at_us": 36_060_000_000}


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


def test_every_audio_track_is_compared() -> None:
    second, third = {**AUDIO, "index": 2}, {**AUDIO, "index": 4}
    streams = probe(VIDEO, AUDIO, second, {"index": 3, "codec_type": "subtitle"}, third)

    def details(*packets: dict[str, Any]) -> dict[str, Any] | None:
        found = probe_detections(streams, 0, 120_000_000, [packet(0, "119.960000"), *packets], None)
        assert codes(found) in ([], ["audio_video_length_mismatch"])
        return found[0].details if found else None

    whole = packet(1, "119.960000")
    assert details(whole, packet(2, "119"), packet(4, "118.5")) is None
    # The one cut short is named, although the others reach the end.
    assert details(whole, packet(2, "119.960000"), packet(4, "69.960000")) == {
        "video_ends_at_us": 120_000_000,
        "audio_ends_at_us": 70_000_000,
        "audio_track": 3,
        "audio_tracks": 3,
        "tracks_apart": 1,
    }
    # Of two, the one furthest from the video: here one that ended before the part read.
    assert details(whole, packet(4, "69.960000")) == {
        "video_ends_at_us": 120_000_000,
        "audio_ends_before_us": 60_000_000,
        "audio_track": 2,
        "audio_tracks": 3,
        "tracks_apart": 2,
    }


def test_the_video_is_compared_with_every_audio_track() -> None:
    # Only audio reaches the part that was read, and one track of it ended before too.
    streams = probe(VIDEO, AUDIO, {**AUDIO, "index": 2})
    (found,) = probe_detections(streams, 0, 300_000_000, [packet(2, "299.960000")], None)
    assert found.details == {
        "video_ends_before_us": 240_000_000,
        "audio_ends_at_us": 300_000_000,
        "audio_track": 2,
        "audio_tracks": 2,
        "tracks_apart": 1,
    }


def test_an_empty_tail_means_the_file_is_cut_off_before_it() -> None:
    # Cut off so far from the end that the part read at the end holds no packet at all.
    found = probe_detections(probe(VIDEO, AUDIO), 0, 300_000_000, [], None)
    assert found == [
        DetectionInput(
            code="truncated", details={"declared_us": 300_000_000, "ends_before_us": 240_000_000}
        )
    ]
    # A long subtitle still there: the file goes on, and only its sound and picture ended.
    subtitle = {"index": 2, "codec_type": "subtitle"}
    found = probe_detections(
        probe(VIDEO, AUDIO, subtitle), 0, 300_000_000, [packet(2, "290.000000")], None
    )
    assert found == []


def test_video_that_ended_before_the_tail_that_was_read() -> None:
    found = probe_detections(
        probe(VIDEO, AUDIO), 0, 300_000_000, [packet(1, "299.980000", "0.020000")], None
    )
    assert found == [
        DetectionInput(
            code="audio_video_length_mismatch",
            details={"video_ends_before_us": 240_000_000, "audio_ends_at_us": 300_000_000},
        )
    ]


def test_missing_bytes_mean_the_file_is_cut_off() -> None:
    whole = [packet(0, "59.960000"), packet(1, "59.980000", "0.020000")]
    found = probe_detections(probe(VIDEO, AUDIO), 0, 60_000_000, whole, None, 4096)
    assert found == [DetectionInput(code="truncated", details={"missing_bytes": 4096})]
    # Also when no duration is declared; and one issue with both facts when the video is short.
    assert probe_detections(probe(VIDEO, AUDIO), 0, None, None, None, 4096) == found
    (both,) = probe_detections(probe(VIDEO, AUDIO), 0, 60_000_000, [], None, 4096)
    assert both.details == {"declared_us": 60_000_000, "ends_before_us": 0, "missing_bytes": 4096}


def test_length_checks_need_a_declared_duration_and_the_tail() -> None:
    assert probe_detections(probe(VIDEO, AUDIO), 0, None, None, None) == []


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


# ---------------------------------------------------------------- with real FFmpeg


def clip(
    path: Path, audio_seconds: int | None, seconds: int = 12, options: Sequence[str] = ()
) -> Path:
    """An H.264 clip with ``audio_seconds`` of AAC audio, or none."""
    args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"]
    args.append(f"testsrc=size=160x120:rate=25:duration={seconds}")
    if audio_seconds is not None:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={audio_seconds}"]
    args += ["-c:v", "libx264", "-preset", "ultrafast"]
    if audio_seconds is not None:
        args += ["-c:a", "aac"]
    subprocess.run([*args, *options, str(path)], check=True)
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
@pytest.mark.parametrize("container", ["mkv", "mp4", "ts"])
@pytest.mark.parametrize("seconds", [20, 80])  # Ended before the last minute, and in it.
def test_a_second_audio_track_cut_short(tmp_path: Path, container: str, seconds: int) -> None:
    source = clip(tmp_path / "source.mkv", 90, seconds=90)

    def two_tracks(name: str, second: int) -> Path:
        path = tmp_path / f"{name}.{container}"
        args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-f", "lavfi"]
        args += ["-i", f"sine=frequency=880:duration={second}", "-map", "0", "-map", "1"]
        subprocess.run([*args, "-c", "copy", "-c:a:1", "aac", str(path)], check=True)
        return path

    whole = two_tracks("whole", 90)
    result = inspect(whole)
    assert result.detections == (), explain(whole, result.detections or ())
    short = two_tracks("short", seconds)
    result = inspect(short)
    assert result.detections is not None
    found = list(result.detections)
    assert codes(found) == ["audio_video_length_mismatch"], explain(short, found)
    details = found[0].details
    assert (details["audio_track"], details["audio_tracks"], details["tracks_apart"]) == (2, 2, 1)


@pytest.mark.ffmpeg
def test_whole_files_whose_video_is_not_the_longest_stream(tmp_path: Path) -> None:
    source = clip(tmp_path / "source.mkv", 12)
    subtitles = tmp_path / "subtitles.srt"
    # On screen from 1 s to 5 minutes: its packet is far before the part that is read.
    subtitles.write_text("1\n00:00:01,000 --> 00:05:00,000\nHello\n", encoding="utf-8")

    def check(name: str, expected: list[str], *args: str) -> Path:
        path = tmp_path / name
        command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), *args, str(path)]
        subprocess.run(command, check=True)
        result = inspect(path)
        assert result.detections is not None
        found = list(result.detections)
        assert codes(found) == expected, explain(path, found)
        return path

    subtitled = ("-i", str(subtitles), "-map", "0", "-map", "1", "-c", "copy", "-c:s")
    long = check("subtitled.mkv", [], *subtitled, "srt")
    check("subtitled.mp4", [], *subtitled, "mov_text")
    check("offset.mkv", [], "-c", "copy", "-output_ts_offset", "36000")
    longer = ("-f", "lavfi", "-i", "sine=duration=20", "-map", "0:v", "-map", "1:a", "-c:v", "copy")
    for name in ("longer.mkv", "longer.mp4", "longer.flv"):
        check(name, ["audio_video_length_mismatch"], *longer, "-c:a", "aac")
    # Cut off, the same file is still reported with where its video ends.
    cut = tmp_path / "cut.mkv"
    cut.write_bytes(long.read_bytes()[: long.stat().st_size * 6 // 10])
    result = inspect(cut)
    assert result.detections is not None and codes(list(result.detections)) == ["truncated"]
    details = result.detections[0].details
    # The video's own 12 s, not the subtitle's 5 minutes; FFmpeg 6.1 adds the audio's lead-in.
    assert 12_000_000 <= int(details["declared_us"]) < 12_100_000
    assert "ends_at_us" in details


@pytest.mark.ffmpeg
def test_a_file_cut_off_far_from_its_end(tmp_path: Path) -> None:
    # 90 s cut to under a third: the last minute, which the length checks read, is all gone.
    full = clip(tmp_path / "full.mp4", 90, seconds=90, options=("-movflags", "+faststart"))
    assert inspect(full).detections == ()
    data = full.read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(data[: len(data) * 3 // 10])
    result = inspect(cut)
    assert result.detections is not None and codes(list(result.detections)) == ["truncated"]
    details = result.detections[0].details
    assert details["missing_bytes"] == len(data) - cut.stat().st_size
    assert "ends_before_us" in details
    # Only the last bytes gone, which no timestamp shows.
    for name in ("full.mp4", "full.mkv"):
        source = full if name == "full.mp4" else clip(tmp_path / name, 12)
        near = tmp_path / f"near-{name}"
        near.write_bytes(source.read_bytes()[:-500])
        result = inspect(near)
        assert result.detections == (
            DetectionInput(code="truncated", details={"missing_bytes": 500}),
        )


@pytest.mark.ffmpeg
def test_a_file_ffprobe_cannot_open_is_unreadable(tmp_path: Path) -> None:
    # An MP4 with its index at the end, cut off before it.
    data = clip(tmp_path / "full.mp4", 12).read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(data[: len(data) // 2])
    with pytest.raises(UnreadableFile) as raised:
        inspect(cut)
    truncated, unreadable = raised.value.detections
    assert truncated.code == "truncated" and list(truncated.details) == ["missing_bytes"]
    assert unreadable == DetectionInput(code="unreadable")
    junk = tmp_path / "junk.mkv"
    junk.write_bytes(b"not a video" * 100)
    with pytest.raises(UnreadableFile) as raised:
        inspect(junk)
    assert codes(list(raised.value.detections)) == ["unreadable"]
    # A file that is not there says nothing about its content.
    with pytest.raises(InspectionError) as missing:
        inspect(tmp_path / "gone.mkv")
    assert not isinstance(missing.value, UnreadableFile)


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
