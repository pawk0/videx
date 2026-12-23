"""The read checks for skipped and repeated segments, over every packet of a file (see the
package docstring)."""

import math
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from videx_collector.detection.read import (
    Continuity,
    ContinuityLog,
    Fragments,
    Gaps,
    GapScan,
    Reach,
    Timeline,
    read_fragments,
)
from videx_collector.detection.repeats import Repeats, RepeatScan
from videx_collector.inspection.ffprobe import find_ffprobe, input_options

# Containers in the ISO BMFF family, which can be fragmented MP4 without timestamps per fragment.
ISO_CONTAINERS = frozenset({"mp4", "mov", "m4a", "3gp", "3g2", "mj2"})
# The timestamp-gap scan reads the whole file, so its time limit grows with the file's size. The
# file is hashed meanwhile, and where the system's file cache does not serve both, each gets
# about half of the disk's speed.
GAP_SCAN_BASE_TIMEOUT = 120.0
GAP_SCAN_MIN_RATE = 2 * 1024 * 1024  # bytes per second
# Packet lines read between progress reports.
GAP_SCAN_REPORT_EVERY = 2048


class ScanCancelled(Exception):
    """The caller cancelled the timestamp-gap scan."""


def scan_timeline(
    path: Path,
    container: str | None,
    ffprobe: str | None = None,
    progress: Callable[[int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    primary_index: int | None = None,
    declared_us: int | None = None,
) -> Timeline:
    """The read checks for skipped and repeated segments (``videx_collector.detection.read``): the
    fragment walk of an ISO BMFF file, then the timestamp-gap check, which lists every packet of
    the file and, for MPEG-TS (``container`` ``mpegts``), logs the breaks in its continuity
    counters.

    ``container``, ``primary_index`` and ``declared_us`` (the duration) are the inspection's; the
    size of the stream with that index is measured from the same packets, and the video stored
    twice (``repeats``) is looked for in it. ``progress`` gets how far into the file (in bytes)
    the packets reached. The timeline's ``gaps`` is None when the timestamp check cannot run: no
    ffprobe, ffprobe failed, stopped before the end or ran out of time, or fragmented MP4 without
    ``tfdt``. ``repeats`` is None in the same cases but the last. When the file's boxes could not
    be read, ``fragments`` is None and nothing else ran. Raises ``ScanCancelled`` when
    ``cancelled``."""
    if cancelled is not None and cancelled():
        raise ScanCancelled("cancelled")
    try:
        fragments = read_fragments(path) if container in ISO_CONTAINERS else Fragments()
    except OSError:
        return Timeline()
    executable = find_ffprobe(ffprobe)
    if executable is None:
        return Timeline(None, fragments, repeats=None)
    scan = _scan_packets(
        path, executable, container, primary_index, declared_us, progress, cancelled
    )
    return Timeline(
        # Where the fragments hide gaps, finding none says nothing.
        None if fragments.hides_gaps else scan.gaps,
        fragments,
        scan.continuity,
        None if primary_index is None else scan.stream_bytes.get(primary_index) or None,
        scan.repeats,
    )


@dataclass(frozen=True, slots=True)
class _PacketScan:
    gaps: Gaps | None = None
    continuity: Continuity = field(default_factory=Continuity)
    stream_bytes: dict[int, int] = field(default_factory=dict[int, int])
    repeats: Repeats | None = None


def _scan_packets(
    path: Path,
    executable: str,
    container: str | None,
    primary_index: int | None,
    declared_us: int | None,
    progress: Callable[[int], None] | None,
    cancelled: Callable[[], bool] | None,
) -> _PacketScan:
    """The timestamp-gap check, the size of each audio and video stream, the video stored twice in
    the primary stream and, for MPEG-TS, the continuity counters from the same run's debug log.
    When ffprobe failed, stopped early or ran out of time, gaps and repeats are None and no size
    is given; the breaks it logged until then still count."""
    mpegts = container == "mpegts"
    try:
        size = path.stat().st_size
        process = subprocess.Popen(
            [
                executable,
                "-v",
                "debug" if mpegts else "error",
                "-show_data_hash",
                "murmur3",  # Far faster than MD5; only equality matters.
                "-show_entries",
                "packet=codec_type,stream_index,pts_time,dts_time,size,pos,flags,data_hash",
                "-of",
                "compact=p=0",
                *input_options(container),
                "-i",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if mpegts else subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return _PacketScan()
    scan = GapScan()
    repeats = RepeatScan()
    stream_bytes = Counter[int]()
    reach = Reach()
    counter = ContinuityLog()
    # Some parsers (HEVC's) log a line or two per frame at debug level, so the log is read as it
    # comes, keeping only the counts, and ffprobe never waits on a full pipe.
    reader = None
    if process.stderr is not None:
        reader = threading.Thread(target=_read_log, args=(process.stderr, counter), daemon=True)
        reader.start()
    watchdog = _Watchdog(process, GAP_SCAN_BASE_TIMEOUT + size / GAP_SCAN_MIN_RATE, cancelled)
    with process:  # Closes the pipes and waits for ffprobe.
        assert process.stdout is not None
        finished = _read_packets(
            process.stdout,
            scan,
            repeats,
            primary_index,
            stream_bytes,
            reach,
            size,
            progress,
            cancelled,
        )
        if not finished:
            process.kill()
        if reader is not None:
            reader.join()  # The log ends when ffprobe exits.
    watchdog.close()
    if not finished or watchdog.reason == "cancelled":
        raise ScanCancelled("cancelled")
    breaks = counter.breaks()
    continuity = Continuity(breaks, scan.first_corrupt_us()) if breaks else Continuity()
    if (
        watchdog.reason is not None
        or process.returncode != 0
        or reach.stopped_early(size, declared_us)
    ):
        # An unfinished listing could miss a gap, and its sizes are too small.
        return _PacketScan(continuity=continuity)
    if progress is not None:
        progress(size)
    return _PacketScan(
        scan.result(), continuity, dict(stream_bytes), repeats.result(scan.origin_us())
    )


def _read_packets(
    lines: Iterable[bytes],
    scan: GapScan,
    repeats: RepeatScan,
    primary_index: int | None,
    stream_bytes: Counter[int],
    reach: Reach,
    size: int,
    progress: Callable[[int], None] | None,
    cancelled: Callable[[], bool] | None,
) -> bool:
    """Feed ffprobe's packet lines to ``scan``, and those of the primary stream to ``repeats``,
    add up each audio and video stream's packet sizes in ``stream_bytes``, and note in ``reach``
    how far every packet came; False when cancelled before the end."""
    for count, raw in enumerate(lines, 1):
        text = raw.decode("ascii", "replace").strip()
        fields = dict(part.split("=", 1) for part in text.split("|") if "=" in part)
        stream = fields.get("stream_index", "")
        pts, dts = _time_us(fields.get("pts_time")), _time_us(fields.get("dts_time"))
        size_text, position = fields.get("size", ""), fields.get("pos", "")
        packet_size = int(size_text) if size_text.isdigit() else 0
        if fields.get("codec_type") in ("audio", "video") and stream.isdigit():
            flags = fields.get("flags", "")
            scan.feed(int(stream), pts, dts, "C" in flags)
            stream_bytes[int(stream)] += packet_size
            if int(stream) == primary_index:
                payload_hash = fields.get("data_hash", "")
                repeats.feed(
                    payload_hash, packet_size, pts if pts is not None else dts, "K" in flags
                )
        reach.feed(
            int(position) if position.isdigit() else None,
            packet_size,
            pts if pts is not None else dts,
        )
        if count % GAP_SCAN_REPORT_EVERY == 0:
            if cancelled is not None and cancelled():
                return False
            if progress is not None:
                progress(min(reach.end_byte, size))
    return True


def _time_us(value: str | None) -> int | None:
    """``pts_time``-style seconds in integer microseconds; None when absent or not a number.

    A float keeps microseconds exactly for any length of video, and parses far faster than
    ``Decimal``, which matters for the hundreds of thousands of packets of a long file."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return round(seconds * 1_000_000) if math.isfinite(seconds) else None


def _read_log(lines: Iterable[bytes], counter: ContinuityLog) -> None:
    for line in lines:
        counter.feed(line)


class _Watchdog:
    """Kills a process when the caller cancels or a time limit passes, even while the process
    prints nothing; ``reason`` then says which."""

    def __init__(
        self, process: subprocess.Popen[bytes], limit: float, cancelled: Callable[[], bool] | None
    ) -> None:
        self.reason: str | None = None
        self._process = process
        self._deadline = time.monotonic() + limit
        self._cancelled = cancelled
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        while not self._stop.wait(0.2):
            if self._cancelled is not None and self._cancelled():
                self.reason = "cancelled"
            elif time.monotonic() > self._deadline:
                self.reason = "timeout"
            else:
                continue
            self._process.kill()
            return

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
