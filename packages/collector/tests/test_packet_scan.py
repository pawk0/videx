"""The packet scan with an ffprobe that fails, hangs, or is stopped."""

import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from videx_collector.detection.read import Continuity, Fragments, Gaps, Timeline
from videx_collector.detection.repeats import Repeats
from videx_collector.inspection import (
    InspectionError,
    ScanCancelled,
    inspect,
    packets,
    scan_timeline,
)

# What a scan that did not finish gives.
FAILED = Timeline(None, Fragments(), repeats=None)

type Standing = Callable[[str], list[list[str]]]


def many_packets(count: int) -> str:
    """Code printing ``count`` packets, more than fit on a command line."""
    return (
        f"for n in range({count}):\n"
        "    print(f'codec_type=video|stream_index=0|pts_time={n / 10}|size=1|pos={n}|flags=K__')\n"
        "sys.stdout.flush()"
    )


@pytest.fixture
def media(tmp_path: Path) -> Path:
    path = tmp_path / "a.mkv"
    path.write_bytes(bytes(5000))
    return path


@pytest.fixture
def standing_in(monkeypatch: pytest.MonkeyPatch) -> Standing:
    """Runs Python ``code`` wherever ffprobe is started; returns the ffprobe command lines."""
    popen = subprocess.Popen

    def prepare(code: str) -> list[list[str]]:
        calls: list[list[str]] = []

        def start(argv: list[str], **options: Any) -> subprocess.Popen[bytes]:
            calls.append(argv)
            return popen([sys.executable, "-c", f"import sys, time\n{code}"], **options)

        monkeypatch.setattr(subprocess, "Popen", start)
        return calls

    return prepare


def packet(stream: int, at: float, size: int = 100, pos: int = 0, kind: str = "video") -> str:
    return (
        f"codec_type={kind}|stream_index={stream}|pts_time={at:.6f}|dts_time={at:.6f}"
        f"|size={size}|pos={pos}|flags=K__"
    )


def printing(*lines: str) -> str:
    return f"print({chr(10).join(lines)!r}, flush=True)"


def test_packets_give_gaps_and_the_primary_streams_size(media: Path, standing_in: Standing) -> None:
    times = [n / 10 for n in range(20)] + [5 + n / 10 for n in range(20)]
    lines = [packet(0, at, pos=n * 125) for n, at in enumerate(times)]
    lines += [packet(1, at, size=7, kind="audio") for at in times]
    # Lines without a usable time, size, position or stream count for nothing.
    lines += [
        "codec_type=video|stream_index=0|pts_time=N/A|dts_time=N/A|size=N/A|pos=N/A|flags=___",
        "codec_type=video|stream_index=0|size=1|flags=___",
        "codec_type=data|stream_index=2|pts_time=nan|size=50|pos=10|flags=___",
        "",
    ]
    calls = standing_in(printing(*lines))
    reached: list[int] = []
    found = scan_timeline(media, "matroska", "ffprobe", reached.append, primary_index=0)
    assert found == Timeline(
        Gaps(1, 2_000_000, 3_000_000, True, 0), Fragments(), Continuity(), 40 * 100 + 1
    )
    assert reached == [5000]
    [argv] = calls
    assert argv[:3] == ["ffprobe", "-v", "error"] and argv[-2:] == ["-i", str(media)]
    assert "-resync_size" not in argv
    assert scan_timeline(media, "matroska", "ffprobe", primary_index=9).video_bytes is None
    assert scan_timeline(media, "matroska", "ffprobe").video_bytes is None


def test_the_primary_stream_is_searched_for_repeats(media: Path, standing_in: Standing) -> None:
    def hashed(stream: int, n: int, at: int) -> str:
        line = packet(stream, at / 10, size=100 + n, kind="video" if stream == 0 else "audio")
        return f"{line}|data_hash=murmur3:{n + 1:016x}{0:016x}"

    order = [*range(20), *range(20), *range(20, 40)]
    lines = [hashed(stream, n, at) for at, n in enumerate(order) for stream in (0, 1)]
    calls = standing_in(printing(*lines))
    found = scan_timeline(media, "matroska", "ffprobe", primary_index=0)
    assert found.repeats == Repeats(1, 0, 2_000_000)
    [argv] = calls
    assert argv[argv.index("-show_data_hash") + 1] == "murmur3"
    # Without a video stream to search there is nothing to find.
    assert scan_timeline(media, "matroska", "ffprobe").repeats == Repeats()


def test_mpegts_is_scanned_past_damage_with_its_log(media: Path, standing_in: Standing) -> None:
    calls = standing_in("sys.exit(1)")
    assert scan_timeline(media, "mpegts", "ffprobe") == FAILED
    [argv] = calls
    assert argv[:3] == ["ffprobe", "-v", "debug"]
    assert argv[argv.index("-resync_size") + 1] == str(2**31 - 1)


def test_a_failed_listing_gives_no_result(media: Path, standing_in: Standing) -> None:
    listing = printing(packet(0, 0.0, pos=4900))
    standing_in(listing)
    assert scan_timeline(media, None, "ffprobe", primary_index=0).video_bytes == 100
    standing_in(f"{listing}\nsys.exit(1)")
    reached: list[int] = []
    assert scan_timeline(media, None, "ffprobe", reached.append, primary_index=0) == FAILED
    assert reached == []


def test_an_ffprobe_that_does_not_start_gives_no_result(
    tmp_path: Path, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = str(tmp_path / "no-such-ffprobe")
    assert scan_timeline(media, None, missing) == FAILED
    with pytest.raises(InspectionError, match="ffprobe could not run: "):
        inspect(media, missing)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert scan_timeline(media, None) == FAILED
    with pytest.raises(InspectionError, match="ffprobe was not found"):
        inspect(media)


def test_a_file_that_is_gone_has_no_timeline(tmp_path: Path) -> None:
    assert scan_timeline(tmp_path / "gone.mp4", "mp4", "ffprobe") == Timeline()


def test_output_that_is_not_json_is_an_error(media: Path, standing_in: Standing) -> None:
    standing_in("print('{')")
    with pytest.raises(InspectionError, match="ffprobe returned unreadable output"):
        inspect(media, "ffprobe")


def test_a_listing_that_takes_too_long_is_stopped(
    media: Path, standing_in: Standing, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(packets, "GAP_SCAN_BASE_TIMEOUT", 0.3)
    standing_in(f"{printing(packet(0, 0.0, pos=4900))}\ntime.sleep(60)")
    started = time.monotonic()
    assert scan_timeline(media, None, "ffprobe", primary_index=0) == FAILED
    assert time.monotonic() - started < 20


@pytest.mark.parametrize("silent", [True, False])
def test_a_running_scan_can_be_cancelled(media: Path, standing_in: Standing, silent: bool) -> None:
    standing_in("time.sleep(60)" if silent else f"{many_packets(3000)}\ntime.sleep(60)")
    asked: list[float] = []

    def cancelled() -> bool:
        asked.append(time.monotonic())
        return len(asked) > 1  # Not yet when the scan starts.

    started = time.monotonic()
    with pytest.raises(ScanCancelled):
        scan_timeline(media, None, "ffprobe", cancelled=cancelled)
    assert time.monotonic() - started < 20


def test_a_cancelled_scan_does_not_start(media: Path, standing_in: Standing) -> None:
    calls = standing_in("")
    with pytest.raises(ScanCancelled):
        scan_timeline(media, None, "ffprobe", cancelled=lambda: True)
    assert calls == []


def test_progress_follows_the_packets(media: Path, standing_in: Standing) -> None:
    standing_in(many_packets(4100))
    reached: list[int] = []
    scan_timeline(media, None, "ffprobe", reached.append, cancelled=lambda: False)
    assert len(reached) == 3 and reached == sorted(reached) and reached[-1] == 5000
