"""The read checks: detected issues found where the whole file is read, which a collection
from the hash cache skips. Raise ``READ_CHECKS_VERSION`` (in ``videx_contracts.detections``,
shared with the server) whenever a change here, or in what the checks read, can give a
different result for the same bytes; the collector then reads known files in full again
(unless "Read files with outdated checks" is off).

They run side by side: the zero-block check during hashing (``videx_collector.hashing``), which
reads every byte, and the timeline checks (``Timeline``), from one more ffprobe run over every
packet and a walk of the file's boxes (``videx_collector.inspection``). The hash
cache remembers both, with the read version they ran under.

Checks and their details:

- ``zero_filled_blocks`` (during hashing): 1 MiB blocks at 1 MiB-aligned offsets that are
  entirely zero bytes, as a download client leaves where it reserved space for data that never
  arrived. Blocks inside padding the container declares (``videx_collector.detection.
  structure``) are meant to be empty and do not count; the container is only looked at when a
  file has such blocks. Details: ``blocks`` (how many), ``first_offset`` (bytes).
- ``timestamp_gaps`` (a full ffprobe packet scan, run only when the file is read): a jump in the
  timestamps of an audio or video stream, as left where a downloader skipped HLS or DASH
  segments that failed. The file still declares its full duration, so ``truncated`` cannot see
  it. Details: ``gaps`` (how many), ``first_at_us`` (where the first starts), ``longest_us``,
  ``in_all_streams`` (every stream checked has a gap), ``backward_jumps``.

The timestamp-gap scan lists every packet of the file (``-show_entries
packet=codec_type,stream_index,pts_time,dts_time,size,pos,flags``), so it reads the whole file,
like hashing: it runs while the file is hashed, so that the disk is read once for both
(``videx_collector.collecting``), and is remembered in the hash cache like the
zero-block check. Each audio or video stream with at least ``GAP_MIN_PACKETS`` timestamped
packets is checked: its ``pts`` (else ``dts``) values are sorted, since B-frames are stored out
of display order, and a step larger than both ``GAP_MIN_US`` and ``GAP_FACTOR`` times the
stream's median positive step is a gap. A gap starts one median step after the packet before it,
not at that packet's end: in MP4 the packet before a gap can have a duration spanning it. Gaps
of different streams that overlap are one gap. Positions are measured from the earliest
timestamp of the streams checked. ``backward_jumps`` is the most times one stream's ``dts``
falls back by more than ``GAP_MIN_US``: HLS discontinuities, such as inserted ads, jump like
that and can also cause forward jumps. A gap in only some streams can be a dropout at the source
rather than a lost segment, though separate DASH audio and video lose fragments separately.
Fragmented MP4 without ``tfdt`` boxes closes up over a lost fragment, so the scan cannot see
gaps there and gives no result (``Fragments.hides_gaps``), nor does it when ffprobe fails.

- ``missing_fragments`` (a walk of the boxes of an ISO BMFF file, run with the timestamp-gap
  scan): a hole in the ``mfhd`` sequence numbers of the fragments (``moof`` boxes) of a
  fragmented MP4, as left where a downloader skipped DASH fragments and joined the rest as they
  were. Details: ``missing`` (how many fragments the numbering skips), ``holes`` (in how many
  places), ``first_offset`` (bytes; where the fragment after the first hole starts).

The fragment walk reads box headers and each fragment's ``mfhd``, not the media data. It counts
the numbering only when every fragment has a number and the numbers rise; their most common step
is the usual one (some packagers count by more than 1), and a step of at least twice that is a
hole. Numbering can legitimately start anywhere, so a missing first fragment is not seen.
Numbering that skips while the timestamps run on may be the packager's, so a hole is reported
only where the timestamps cannot contradict it: with a timestamp gap, when the fragments have no
``tfdt``, or when the timestamp scan failed. The two checks make up the ``Timeline``; it is
complete when the timestamp scan ran, or when it could not run for lack of ``tfdt`` and the
fragment numbers stand in for it.

ffprobe exits normally even when its demuxer gave up partway, so a scan counts as unfinished,
which is the same as failed, when its packets stop more than ``REACH_TOLERANCE_US`` before the
duration the file declares while more than ``REACH_MIN_UNREAD`` bytes, and twice its largest
packet, are left unread (``Reach``). Both must hold: a cut-off file also ends early but is read
to its end, and an index at the end of a file is unread but comes after its last packet. The
MPEG-TS demuxer gives up where it finds no packet within 64 KiB, as in a zero-filled piece of a
download, so its limit is raised (``videx_collector.inspection``) and it reads on past the
damage, which then shows as a gap.

- ``continuity_breaks`` (ffprobe's debug log of the timestamp-gap scan, for MPEG-TS files only):
  the 4-bit continuity counter of a transport-stream PID skips, as where a downloader skipped
  HLS segments and joined the rest as they were. Details: ``breaks`` (the most breaks of any
  one PID; one lost segment breaks every PID once), and ``first_at_us`` where the first packet
  the demuxer marked corrupt starts, measured like the timestamp gaps; left out when no audio
  or video packet was marked.

ffmpeg logs a break ("Continuity check failed for pid N") only at debug level, so the packet
scan of an MPEG-TS file runs at that level. Probing reads the start of the file and seeks back,
so breaks there are logged twice; only lines after ``After avformat_find_stream_info()`` count,
or all of them when that line is missing. Some packagers restart the counters in every segment,
so breaks are reported under the same rule as fragment numbers: with a timestamp gap, or when
the timestamp scan failed. They come from the same ffprobe run, so a scan that failed or ran
out of time still reports the breaks it logged before stopping.

- ``repeated_video`` (the same packet scan): a piece of the video stored twice in a row, as where
  a downloader wrote an HLS segment twice, or part of one and then all of it. Specified in
  ``videx_collector.detection.repeats``. A scan that failed gives no result.
"""

import os
import re
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

from videx_collector.detection.repeats import Repeats
from videx_collector.detection.structure import boxes
from videx_contracts.detections import DetectionInput

ZERO_BLOCK = 1024 * 1024
GAP_MIN_US = 1_000_000
GAP_FACTOR = 10
GAP_MIN_PACKETS = 3
REACH_TOLERANCE_US = 2_000_000
REACH_MIN_UNREAD = 1024 * 1024

_ZEROS = bytes(ZERO_BLOCK)


@dataclass(frozen=True, slots=True)
class ZeroBlocks:
    """What the zero-block scan of a whole file found."""

    blocks: int = 0
    first_offset: int | None = None

    def detection(self) -> DetectionInput | None:
        if not self.blocks or self.first_offset is None:
            return None
        return DetectionInput(
            code="zero_filled_blocks",
            details={"blocks": self.blocks, "first_offset": self.first_offset},
        )


class ZeroScan:
    """Finds the all-zero aligned blocks of a file fed to it in order, chunk by chunk."""

    def __init__(self) -> None:
        # (start, end) offsets of the stretches of such blocks.
        self._runs: list[tuple[int, int]] = []

    @property
    def end(self) -> int:
        """Where the last all-zero block found ends; 0 when there is none."""
        return self._runs[-1][1] if self._runs else 0

    def feed(self, offset: int, chunk: bytes) -> None:
        """``chunk`` starts ``offset`` bytes into the file. A block cut by a chunk boundary is
        skipped; hashing reads chunks that are a whole number of blocks."""
        # ``startswith`` compares in place, as fast as hashing reads even when all is zero;
        # comparing a memoryview or a slice is far slower.
        for start in range(-offset % ZERO_BLOCK, len(chunk) - ZERO_BLOCK + 1, ZERO_BLOCK):
            if chunk.startswith(_ZEROS, start):
                at = offset + start
                if self.end == at and self._runs:
                    self._runs[-1] = (self._runs[-1][0], at + ZERO_BLOCK)
                else:
                    self._runs.append((at, at + ZERO_BLOCK))

    def result(self, padding: Iterable[tuple[int, int]] = ()) -> ZeroBlocks:
        """The blocks found, but for those wholly inside one of the ``padding`` areas, given as
        (start, end) offsets."""
        areas = list(padding)
        blocks, first = 0, None
        for start, end in self._runs:
            for at in range(start, end, ZERO_BLOCK):
                if any(a <= at and at + ZERO_BLOCK <= b for a, b in areas):
                    continue
                blocks += 1
                first = at if first is None else first
        return ZeroBlocks(blocks, first)


# ---------------------------------------------------------------- timestamp gaps


@dataclass(frozen=True, slots=True)
class Gaps:
    """What the timestamp-gap scan of a whole file found."""

    gaps: int = 0
    first_at_us: int = 0
    longest_us: int = 0
    in_all_streams: bool = False
    backward_jumps: int = 0

    def detection(self) -> DetectionInput | None:
        if not self.gaps:
            return None
        return DetectionInput(
            code="timestamp_gaps",
            details={
                "gaps": self.gaps,
                "first_at_us": self.first_at_us,
                "longest_us": self.longest_us,
                "in_all_streams": self.in_all_streams,
                "backward_jumps": self.backward_jumps,
            },
        )


class GapScan:
    """Collects the packets of a file's audio and video streams, in file order, and finds the
    gaps in their timestamps."""

    def __init__(self) -> None:
        self._times: dict[int, list[int]] = {}
        self._last_dts: dict[int, int] = {}
        self._backward: dict[int, int] = {}
        self._first_corrupt: int | None = None

    def feed(
        self, stream: int, pts_us: int | None, dts_us: int | None, corrupt: bool = False
    ) -> None:
        """One packet of an audio or video stream; times in microseconds, None when unknown.
        ``corrupt``: the demuxer marked the packet corrupt (in MPEG-TS, after a counter break)."""
        at = pts_us if pts_us is not None else dts_us
        if at is not None:
            self._times.setdefault(stream, []).append(at)
            if corrupt and self._first_corrupt is None:
                self._first_corrupt = at
        if dts_us is not None:
            last = self._last_dts.get(stream)
            if last is not None and dts_us < last - GAP_MIN_US:
                self._backward[stream] = self._backward.get(stream, 0) + 1
            self._last_dts[stream] = dts_us

    def origin_us(self) -> int | None:
        """The earliest timestamp of the streams checked, from which positions count."""
        return min(
            (min(t) for t in self._times.values() if len(t) >= GAP_MIN_PACKETS), default=None
        )

    def first_corrupt_us(self) -> int | None:
        """Where the first packet marked corrupt starts, measured like the gaps."""
        origin = self.origin_us()
        if self._first_corrupt is None or origin is None:
            return None
        return max(0, self._first_corrupt - origin)

    def result(self) -> Gaps:
        found: list[tuple[int, int]] = []  # (start, end) of every stream's gaps
        streams_checked = streams_gapped = 0
        origin: int | None = None
        for times in self._times.values():
            if len(times) < GAP_MIN_PACKETS:
                continue
            times.sort()
            streams_checked += 1
            origin = times[0] if origin is None else min(origin, times[0])
            gaps = _stream_gaps(times)
            if gaps:
                streams_gapped += 1
                found.extend(gaps)
        if not found or origin is None:
            return Gaps()
        found.sort()
        merged = [found[0]]
        for start, end in found[1:]:
            if start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return Gaps(
            gaps=len(merged),
            first_at_us=merged[0][0] - origin,
            longest_us=max(end - start for start, end in merged),
            in_all_streams=streams_gapped == streams_checked,
            backward_jumps=max(self._backward.values(), default=0),
        )


def _stream_gaps(times: list[int]) -> list[tuple[int, int]]:
    """The gaps between sorted timestamps, each as (start, end)."""
    steps = [b - a for a, b in pairwise(times)]
    positive = [s for s in steps if s > 0]
    if not positive:
        return []
    median = int(statistics.median(positive))
    threshold = max(GAP_MIN_US, GAP_FACTOR * median)
    return [(times[i] + median, times[i + 1]) for i, step in enumerate(steps) if step > threshold]


@dataclass(slots=True)
class Reach:
    """How far into the file and its timeline the packets of a scan came."""

    end_byte: int = 0  # 0 while no packet said where it is.
    largest: int = 0
    first_us: int | None = None
    last_us: int | None = None

    def feed(self, position: int | None, size: int, at_us: int | None) -> None:
        """One packet of any stream; None when unknown."""
        if position is not None:
            self.end_byte = max(self.end_byte, position + size)
            self.largest = max(self.largest, size)
        if at_us is not None:
            self.first_us = at_us if self.first_us is None else min(self.first_us, at_us)
            self.last_us = at_us if self.last_us is None else max(self.last_us, at_us)

    def stopped_early(self, file_size: int, declared_us: int | None) -> bool:
        """Whether the demuxer gave up before the end of the file (see the module docstring)."""
        if declared_us is None or not self.end_byte or self.first_us is None:
            return False
        assert self.last_us is not None
        unread = file_size - self.end_byte
        return declared_us - (self.last_us - self.first_us) > REACH_TOLERANCE_US and unread > max(
            REACH_MIN_UNREAD, 2 * self.largest
        )


# ---------------------------------------------------------------- MPEG-TS continuity

_BREAK = re.compile(rb"Continuity check failed for pid (\d+)")
_PROBED = b"After avformat_find_stream_info()"


@dataclass(frozen=True, slots=True)
class Continuity:
    """What ffprobe's debug log of an MPEG-TS file showed of its continuity counters; the
    default also stands for any other file."""

    breaks: int = 0
    first_at_us: int | None = None

    def detection(self) -> DetectionInput | None:
        if not self.breaks:
            return None
        details: dict[str, bool | int | str] = {"breaks": self.breaks}
        if self.first_at_us is not None:
            details["first_at_us"] = self.first_at_us
        return DetectionInput(code="continuity_breaks", details=details)


class ContinuityLog:
    """Counts the continuity-counter breaks of each PID in ffprobe's debug log, fed line by
    line; only those logged after probing, unless probing never ended."""

    def __init__(self) -> None:
        self._probing: dict[int, int] = {}
        self._reading: dict[int, int] = {}
        self._probed = False

    def feed(self, line: bytes) -> None:
        if _PROBED in line:
            self._probed = True
            return
        found = _BREAK.search(line)
        if found is not None:
            counts = self._reading if self._probed else self._probing
            pid = int(found.group(1))
            counts[pid] = counts.get(pid, 0) + 1

    def breaks(self) -> int:
        """The most breaks of any one PID."""
        return max((self._reading if self._probed else self._probing).values(), default=0)


# ---------------------------------------------------------------- fragmented MP4


@dataclass(frozen=True, slots=True)
class Fragments:
    """What the fragment walk of an ISO BMFF file found; the default also stands for a file
    that is not fragmented, or not ISO BMFF at all."""

    fragmented: bool = False
    timed: bool = False  # Some fragment has a ``tfdt`` box.
    numbered: bool = False  # Every fragment has a sequence number and they rise.
    missing: int = 0
    holes: int = 0
    first_offset: int = 0

    @property
    def hides_gaps(self) -> bool:
        """Fragmented without ``tfdt``: a demuxer runs the timestamps on across a lost
        fragment, so the timestamp-gap scan cannot see it."""
        return self.fragmented and not self.timed

    def detection(self) -> DetectionInput | None:
        if not self.missing:
            return None
        return DetectionInput(
            code="missing_fragments",
            details={
                "missing": self.missing,
                "holes": self.holes,
                "first_offset": self.first_offset,
            },
        )


def read_fragments(path: Path) -> Fragments:
    """The fragment walk of an ISO BMFF file (MP4, MOV): reads box headers and each fragment's
    ``mfhd`` sequence number, and stops at the first damaged header."""
    sequences: list[int | None] = []
    offsets: list[int] = []
    timed = False
    with path.open("rb") as handle:
        file_end = handle.seek(0, os.SEEK_END)
        for kind, pos, header, size in boxes(handle, 0, file_end):
            if kind != b"moof":
                continue
            sequence = None
            for child, child_pos, child_header, child_size in boxes(
                handle, pos + header, pos + size
            ):
                if child == b"mfhd" and child_size >= child_header + 8:
                    _ = handle.seek(child_pos + child_header + 4)  # After version and flags.
                    sequence = int.from_bytes(handle.read(4), "big")
                elif child == b"traf" and not timed:
                    start, end = child_pos + child_header, child_pos + child_size
                    timed = any(k == b"tfdt" for k, *_ in boxes(handle, start, end))
            sequences.append(sequence)
            offsets.append(pos)
    return _numbering(sequences, offsets, timed)


def _numbering(sequences: list[int | None], offsets: list[int], timed: bool) -> Fragments:
    """The holes in the fragments' sequence numbers; ``offsets`` are where the fragments start."""
    if not sequences:
        return Fragments()
    numbers = [n for n in sequences if n is not None]
    steps = [b - a for a, b in pairwise(numbers)]
    if len(numbers) != len(sequences) or not steps or min(steps) <= 0:
        return Fragments(fragmented=True, timed=timed)
    usual = statistics.mode(steps)
    holes = [i for i, step in enumerate(steps) if step >= 2 * usual]
    return Fragments(
        fragmented=True,
        timed=timed,
        numbered=True,
        missing=sum(steps[i] // usual - 1 for i in holes),
        holes=len(holes),
        first_offset=offsets[holes[0] + 1] if holes else 0,
    )


@dataclass(frozen=True, slots=True)
class Timeline:
    """The checks for segments a downloader skipped or repeated, which run while it is hashed: the
    timestamp-gap scan (``gaps``; None when it could not run), the fragment walk (``fragments``;
    None when the file's boxes could not be read), the MPEG-TS continuity counters, read from the
    same ffprobe run as the gaps, so they need not count towards completeness, and the video
    stored twice (``repeats``; None when that run did not finish).

    ``video_bytes`` is no check: the size of the primary video stream, measured from the same
    packets (``TechnicalMetadata.video_stream_bytes``); None when unknown."""

    gaps: Gaps | None = None
    fragments: Fragments | None = None
    continuity: Continuity = Continuity()
    video_bytes: int | None = None
    repeats: Repeats | None = field(default_factory=Repeats)

    @property
    def complete(self) -> bool:
        """Whether a skipped or repeated segment would have been seen."""
        if self.fragments is None or self.repeats is None:
            return False
        if self.gaps is not None:
            return True
        return self.fragments.hides_gaps and self.fragments.numbered

    @property
    def failed(self) -> bool:
        """Whether a check did not finish that another read could: unlike fragments without
        start times or usable numbers, which no read can check."""
        if self.fragments is None or self.repeats is None:
            return True
        return self.gaps is None and not self.fragments.hides_gaps

    def detections(self) -> list[DetectionInput]:
        found: list[DetectionInput] = []
        gap = None if self.gaps is None else self.gaps.detection()
        if gap is not None:
            found.append(gap)
        # Numbering that skips, or counters that break, while the timestamps run on may be the
        # packager's.
        hole = None if self.fragments is None else self.fragments.detection()
        for doubtful in (hole, self.continuity.detection()):
            if doubtful is not None and (gap is not None or self.gaps is None):
                found.append(doubtful)
        repeat = None if self.repeats is None else self.repeats.detection()
        if repeat is not None:
            found.append(repeat)
        return found
