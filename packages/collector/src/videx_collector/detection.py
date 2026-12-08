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

Packet ends are found by one more ffprobe run that reads the packets from ``TAIL_US`` before
the declared end (``-read_intervals START%``, from the keyframe before it to the end of the
file). A packet ends at its ``pts`` (else ``dts``) plus its duration; ends are measured from
``format.start_time``. Without a declared duration, the length checks have nothing to compare
and find nothing.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import cast

from videx_contracts.detections import DetectionInput, DetectionSet

DETECTOR_VERSION = 1
ZERO_BLOCK = 1024 * 1024
LENGTH_TOLERANCE_US = 2_000_000
TAIL_US = 60_000_000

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
    zeros: ZeroBlocks | None, probed: tuple[DetectionInput, ...] | None
) -> DetectionSet | None:
    """The set a collection sends: complete only when both the read and ffprobe checks ran,
    and None when neither did (no claim at all)."""
    if zeros is None and probed is None:
        return None
    items = [*(probed or ())]
    zero = None if zeros is None else zeros.detection()
    if zero is not None:
        items.append(zero)
    return DetectionSet(
        detector_version=DETECTOR_VERSION,
        complete=zeros is not None and probed is not None,
        items=sorted(items, key=lambda d: d.code),
    )
