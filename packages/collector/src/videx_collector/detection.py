"""Detected issues: checks of a file's bytes for defects that need no judgment (docs/DESIGN.md
"Detected issues"). Raise ``DETECTOR_VERSION`` whenever a change here, or in what the checks
read, can give a different result for the same bytes.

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
the declared end (``-read_intervals START%``, from the keyframe before it to the end of the
file). A packet ends at its ``pts`` (else ``dts``) plus its duration; ends are measured from
``format.start_time``. Without a declared duration, the length checks have nothing to compare
and find nothing.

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
cannot see gaps there and does not run (``fragmented_without_tfdt``); nor does it run when
ffprobe fails, so the set is then incomplete.
"""

import os
import statistics
import struct
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO, cast

from videx_contracts.detections import DetectionInput, DetectionSet

DETECTOR_VERSION = 2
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

    def feed(self, stream: int, pts_us: int | None, dts_us: int | None) -> None:
        """One packet of an audio or video stream; times in microseconds, None when unknown."""
        at = pts_us if pts_us is not None else dts_us
        if at is not None:
            self._times.setdefault(stream, []).append(at)
        if dts_us is not None:
            last = self._last_dts.get(stream)
            if last is not None and dts_us < last - GAP_MIN_US:
                self._backward[stream] = self._backward.get(stream, 0) + 1
            self._last_dts[stream] = dts_us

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


def fragmented_without_tfdt(path: Path) -> bool:
    """Whether an ISO BMFF file (MP4, MOV) is fragmented and no fragment has a ``tfdt`` box:
    then a demuxer runs the timestamps on across a lost fragment. Reads box headers only."""
    with path.open("rb") as handle:
        file_end = handle.seek(0, os.SEEK_END)
        fragmented = False
        for kind, pos, header, size in _boxes(handle, 0, file_end):
            if kind != b"moof":
                continue
            fragmented = True
            for child, child_pos, child_header, child_size in _boxes(
                handle, pos + header, pos + size
            ):
                if child != b"traf":
                    continue
                start, end = child_pos + child_header, child_pos + child_size
                if any(k == b"tfdt" for k, *_ in _boxes(handle, start, end)):
                    return False
        return fragmented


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
    gaps: Gaps | None = None,
) -> DetectionSet | None:
    """The set a collection sends: complete only when the zero-block, ffprobe and
    timestamp-gap checks all ran, and None when none did (no claim at all)."""
    if zeros is None and probed is None and gaps is None:
        return None
    items = [*(probed or ())]
    for found in (zeros, gaps):
        detection = None if found is None else found.detection()
        if detection is not None:
            items.append(detection)
    return DetectionSet(
        detector_version=DETECTOR_VERSION,
        complete=zeros is not None and probed is not None and gaps is not None,
        items=sorted(items, key=lambda d: d.code),
    )
