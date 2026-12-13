"""Detected issues: checks of a file's bytes for defects that need no judgment (docs/DESIGN.md
"Detected issues"). Raise ``DETECTOR_VERSION`` (in ``videx_contracts.detections``, shared with the
server) whenever a change here, or in what the checks read, can give a different result for the
same bytes.

Checks and their details:

- ``zero_filled_blocks`` (during hashing, which reads every byte): 1 MiB blocks at 1 MiB-aligned
  offsets that are entirely zero bytes, as a download client leaves where it reserved space
  for data that never arrived. Details: ``blocks`` (how many), ``first_offset`` (bytes).
- ``truncated`` (ffprobe): the primary video stream's last packet ends more than
  ``LENGTH_TOLERANCE_US`` before the duration the file declares (``format.duration``, else
  the stream's), which a cut-off file keeps from its header. Details: ``declared_us``,
  ``ends_at_us``.
- ``audio_missing`` (ffprobe): no stream of type ``audio``. No details.
- ``audio_video_length_mismatch`` (ffprobe): the last audio packet (of any audio stream) and the
  primary video stream's last packet end more than ``LENGTH_TOLERANCE_US`` apart. Details:
  ``video_ends_at_us`` and ``audio_ends_at_us``; when no audio packet is in the part of the
  file read, ``audio_ends_before_us`` (where that part starts) instead of the latter.
- ``mixed_interlacing`` (ffprobe): the primary stream declares no field order and the frames
  sampled for its scan type (``videx_collector.inspection``) mix interlaced and progressive
  ones. Details: ``interlaced_frames``, ``sampled_frames``.

- ``timestamp_gaps`` (a full ffprobe packet scan, run only when the file is read): a jump in the
  timestamps of an audio or video stream, as left where a downloader skipped HLS or DASH
  segments that failed. The file still declares its full duration, so ``truncated`` cannot see
  it. Details: ``gaps`` (how many), ``first_at_us`` (where the first starts), ``longest_us``,
  ``in_all_streams`` (every stream checked has a gap), ``backward_jumps``.

Packet ends are found by one more ffprobe run that reads the packets from ``TAIL_US`` before
the declared end (``-read_intervals START%END``, from the keyframe before it to the end of the
file). ``END`` is ``TAIL_READ_END_S`` (``videx_collector.inspection``), later than any packet:
ffprobe reads the end fields of an interval without an end, unset, and where memory is not
zeroed, as on Windows, the read then stops after an arbitrary number of packets. A packet ends
at its ``pts`` (else ``dts``) plus its duration; ends are measured from ``format.start_time``.
Without a declared duration, the length checks have nothing to compare and find nothing.

The timestamp-gap scan lists every packet of the file (``-show_entries
packet=codec_type,stream_index,pts_time,dts_time,pos``), so it reads the whole file once more,
like hashing: it runs after a read and is remembered in the hash cache like the zero-block
check. Each audio or video stream with at least ``GAP_MIN_PACKETS`` timestamped packets is
checked: its ``pts`` (else ``dts``) values are sorted, since B-frames are stored out of display
order, and a step larger than both ``GAP_MIN_US`` and ``GAP_FACTOR`` times the stream's median
positive step is a gap. A gap starts one median step after the packet before it, not at that
packet's end: in MP4 the packet before a gap can have a duration spanning it. Gaps of
different streams that overlap are one gap. Positions are measured from the earliest
timestamp of the streams checked. ``backward_jumps`` is the most times one stream's ``dts``
falls back by more than ``GAP_MIN_US``: HLS discontinuities, such as inserted ads, jump like
that and can also cause forward jumps. A gap in only some streams can be a dropout at the
source rather than a lost segment, though separate DASH audio and video lose fragments
separately. Fragmented MP4 without ``tfdt`` boxes closes up over a lost fragment, so the scan
cannot see gaps there and does not run (``Fragments.hides_gaps``); nor does it run when ffprobe
fails.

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
"""

import os
import re
import statistics
import struct
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO, cast

from videx_contracts.detections import DETECTOR_VERSION, DetectionInput, DetectionSet

ZERO_BLOCK = 1024 * 1024
LENGTH_TOLERANCE_US = 2_000_000
TAIL_US = 60_000_000
GAP_MIN_US = 1_000_000
GAP_FACTOR = 10
GAP_MIN_PACKETS = 3

_ZEROS = bytes(ZERO_BLOCK)

type JsonObject = dict[str, object]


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
    """Counts the all-zero aligned blocks of a file fed to it in order, chunk by chunk."""

    def __init__(self) -> None:
        self.blocks = 0
        self.first_offset: int | None = None

    def feed(self, offset: int, chunk: bytes) -> None:
        """``chunk`` starts ``offset`` bytes into the file. A block cut by a chunk boundary is
        skipped; hashing reads chunks that are a whole number of blocks."""
        # ``startswith`` compares in place, as fast as hashing reads even when all is zero;
        # comparing a memoryview or a slice is far slower.
        for start in range(-offset % ZERO_BLOCK, len(chunk) - ZERO_BLOCK + 1, ZERO_BLOCK):
            if chunk.startswith(_ZEROS, start):
                self.blocks += 1
                if self.first_offset is None:
                    self.first_offset = offset + start

    def result(self) -> ZeroBlocks:
        return ZeroBlocks(self.blocks, self.first_offset)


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

    def _origin(self) -> int | None:
        """The earliest timestamp of the streams checked, from which positions count."""
        return min(
            (min(t) for t in self._times.values() if len(t) >= GAP_MIN_PACKETS), default=None
        )

    def first_corrupt_us(self) -> int | None:
        """Where the first packet marked corrupt starts, measured like the gaps."""
        origin = self._origin()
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


def _boxes(handle: BinaryIO, start: int, end: int) -> Iterator[tuple[bytes, int, int, int]]:
    """(type, offset, header size, size) of the ISO BMFF boxes between two file offsets; stops
    at the first damaged header."""
    pos = start
    while pos + 8 <= end:
        _ = handle.seek(pos)
        head = handle.read(16)
        if len(head) < 8:
            return
        size, kind = struct.unpack_from(">I4s", head)
        header = 8
        if size == 1:
            if len(head) < 16:
                return
            size, header = struct.unpack_from(">Q", head, 8)[0], 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind, pos, header, size
        pos += size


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
        for kind, pos, header, size in _boxes(handle, 0, file_end):
            if kind != b"moof":
                continue
            sequence = None
            for child, child_pos, child_header, child_size in _boxes(
                handle, pos + header, pos + size
            ):
                if child == b"mfhd" and child_size >= child_header + 8:
                    _ = handle.seek(child_pos + child_header + 4)  # After version and flags.
                    sequence = int.from_bytes(handle.read(4), "big")
                elif child == b"traf" and not timed:
                    start, end = child_pos + child_header, child_pos + child_size
                    timed = any(k == b"tfdt" for k, *_ in _boxes(handle, start, end))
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
    """The checks for segments a downloader skipped, which run after a read: the timestamp-gap
    scan (``gaps``; None when it could not run), the fragment walk (``fragments``; None when the
    file's boxes could not be read), and the MPEG-TS continuity counters, read from the same
    ffprobe run as the gaps, so they need not count towards completeness."""

    gaps: Gaps | None = None
    fragments: Fragments | None = None
    continuity: Continuity = Continuity()

    @property
    def complete(self) -> bool:
        """Whether a skipped segment would have been seen."""
        if self.fragments is None:
            return False
        if self.gaps is not None:
            return True
        return self.fragments.hides_gaps and self.fragments.numbered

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
        return found


# ---------------------------------------------------------------- ffprobe checks


def _obj(value: object) -> JsonObject:
    return cast(JsonObject, value) if isinstance(value, dict) else {}


def _list(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def _micros(value: object) -> int | None:
    """Seconds as ffprobe prints them, in integer microseconds; None when not a number."""
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return None
    try:
        seconds = Decimal(str(value))
    except InvalidOperation:
        return None
    if not seconds.is_finite():
        return None
    return int((seconds * 1_000_000).to_integral_value())


def tail_start_us(declared_us: int) -> int:
    """Where the packet read for the length checks starts."""
    return max(0, declared_us - TAIL_US)


def stream_ends(packets: Sequence[object], start_us: int) -> dict[int, int]:
    """Each stream's latest packet end among ``packets``, measured from ``start_us``."""
    ends: dict[int, int] = {}
    for raw in packets:
        packet = _obj(raw)
        index = packet.get("stream_index")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        at = _micros(packet.get("pts_time"))
        if at is None:
            at = _micros(packet.get("dts_time"))
        if at is None:
            continue
        end = at + (_micros(packet.get("duration_time")) or 0) - start_us
        ends[index] = max(end, ends.get(index, end))
    return ends


def probe_detections(
    data: object,
    primary_index: int | None,
    declared_us: int | None,
    packets: Sequence[object] | None,
    frames: Sequence[object] | None,
) -> list[DetectionInput]:
    """The ffprobe checks, from ``-show_format -show_streams`` output (``data``), the tail
    packets (``packets``; None when not read, because nothing was declared to compare with),
    and the frames sampled for scan type (``frames``)."""
    root = _obj(data)
    streams = [_obj(s) for s in _list(root.get("streams"))]
    audio = {s.get("index") for s in streams if s.get("codec_type") == "audio"}
    found: list[DetectionInput] = []
    if not audio:
        found.append(DetectionInput(code="audio_missing"))
    if packets is not None and primary_index is not None and declared_us is not None:
        start = _micros(_obj(root.get("format")).get("start_time")) or 0
        ends = stream_ends(packets, start)
        video_end = ends.get(primary_index)
        if video_end is not None and declared_us - video_end > LENGTH_TOLERANCE_US:
            found.append(
                DetectionInput(
                    code="truncated",
                    details={"declared_us": declared_us, "ends_at_us": video_end},
                )
            )
        if video_end is not None and audio:
            audio_ends = [e for i, e in ends.items() if i in audio]
            if audio_ends:
                audio_end = max(audio_ends)
                if abs(video_end - audio_end) > LENGTH_TOLERANCE_US:
                    found.append(
                        DetectionInput(
                            code="audio_video_length_mismatch",
                            details={"video_ends_at_us": video_end, "audio_ends_at_us": audio_end},
                        )
                    )
            else:  # The audio ended before the part of the file that was read.
                before = tail_start_us(declared_us)
                if video_end - before > LENGTH_TOLERANCE_US:
                    found.append(
                        DetectionInput(
                            code="audio_video_length_mismatch",
                            details={"video_ends_at_us": video_end, "audio_ends_before_us": before},
                        )
                    )
    if frames:
        flags = [_obj(f).get("interlaced_frame") for f in frames]
        interlaced = sum(1 for f in flags if f == 1)
        if 0 < interlaced < len(flags) and all(f in (0, 1) for f in flags):
            found.append(
                DetectionInput(
                    code="mixed_interlacing",
                    details={"interlaced_frames": interlaced, "sampled_frames": len(flags)},
                )
            )
    return sorted(found, key=lambda d: d.code)


def detection_set(
    zeros: ZeroBlocks | None,
    probed: tuple[DetectionInput, ...] | None,
    timeline: Timeline | None = None,
) -> DetectionSet | None:
    """The set a collection sends: complete only when the zero-block and ffprobe checks ran and
    the timeline was checked, and None when no check ran (no claim at all)."""
    if zeros is None and probed is None and timeline is None:
        return None
    items = [*(probed or ())]
    zero = None if zeros is None else zeros.detection()
    if zero is not None:
        items.append(zero)
    if timeline is not None:
        items.extend(timeline.detections())
    return DetectionSet(
        detector_version=DETECTOR_VERSION,
        complete=zeros is not None
        and probed is not None
        and timeline is not None
        and timeline.complete,
        items=sorted(items, key=lambda d: d.code),
    )
