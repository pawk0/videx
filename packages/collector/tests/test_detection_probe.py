"""The probe checks for detected issues (videx_collector.detection.probe)."""

import json
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from videx_collector.detection.probe import probe_detections, stream_ends
from videx_collector.inspection import inspect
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
