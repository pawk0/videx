"""The probe checks: detected issues found with the media inspection (``videx_collector.
inspection``), which any collection can run again without reading the whole file. Raise
``PROBE_CHECKS_VERSION`` (in ``videx_contracts.detections``, shared with the server) whenever a
change here, or in what the checks read, can give a different result for the same bytes; the
collector then inspects known files again, but reads none of them in full.

Checks and their details:

- ``unreadable``: ffprobe could not open the file and said its data is invalid
  (``videx_collector.inspection``), such as an MP4 without its index. No details.
- ``truncated``: the file is shorter than its container declares
  (``videx_collector.detection.structure``), or the primary video stream's last packet ends more
  than ``LENGTH_TOLERANCE_US`` before the duration the file declares (``format.duration``, else
  the stream's), which a cut-off file keeps from its header. Details: ``missing_bytes`` for the
  first; ``declared_us`` and ``ends_at_us`` for the second, or, when the part of the file read
  holds no packet of any stream, ``ends_before_us`` (where that part starts) instead of the
  latter.
- ``audio_missing``: no stream of type ``audio``. No details.
- ``audio_video_length_mismatch``: the last audio packet (of any audio stream) and the primary
  video stream's last packet end more than ``LENGTH_TOLERANCE_US`` apart. Details:
  ``video_ends_at_us`` and ``audio_ends_at_us``; when no audio packet is in the part of the
  file read, ``audio_ends_before_us`` (where that part starts) instead of the latter, and
  likewise ``video_ends_before_us`` instead of the former when no video packet is.
- ``mixed_interlacing``: the primary stream declares no field order and the frames sampled for
  its scan type (``videx_collector.inspection``) mix interlaced and progressive ones. Details:
  ``interlaced_frames``, ``sampled_frames``.

Packet ends are found by one more ffprobe run that reads the packets from ``TAIL_US`` before
the declared end (``-read_intervals START%END``, from the keyframe before it to the end of the
file). ``END`` is ``TAIL_READ_END_S`` (``videx_collector.inspection``), later than any packet:
ffprobe reads the end fields of an interval without an end, unset, and where memory is not
zeroed, as on Windows, the read then stops after an arbitrary number of packets. A packet ends
at its ``pts`` (else ``dts``) plus its duration; ends are measured from ``format.start_time``.
Without a declared duration, the length checks have nothing to compare and find nothing.

The probe checks run together or not at all: when the tail packets cannot be read, the
inspection reports none of them (``Inspection.detections`` is None). The exception is a file
ffprobe cannot open, which has only ``unreadable`` and the container's size to go by; its run is
incomplete, so any later run that reads the file replaces it.
"""

from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import cast

from videx_contracts.detections import Details, DetectionInput

LENGTH_TOLERANCE_US = 2_000_000
TAIL_US = 60_000_000

type JsonObject = dict[str, object]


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
    missing: int = 0,
) -> list[DetectionInput]:
    """The probe checks, from ``-show_format -show_streams`` output (``data``), the tail
    packets (``packets``; None when not read, because nothing was declared to compare with),
    the frames sampled for scan type (``frames``), and the bytes the file is shorter than its
    container declares (``missing``)."""
    root = _obj(data)
    streams = [_obj(s) for s in _list(root.get("streams"))]
    audio = {s.get("index") for s in streams if s.get("codec_type") == "audio"}
    found: list[DetectionInput] = []
    if not audio:
        found.append(DetectionInput(code="audio_missing"))
    cut: Details = {}
    if packets is not None and primary_index is not None and declared_us is not None:
        start = _micros(_obj(root.get("format")).get("start_time")) or 0
        ends = stream_ends(packets, start)
        tail = tail_start_us(declared_us)
        video_end = ends.get(primary_index)
        audio_end = max((e for i, e in ends.items() if i in audio), default=None)
        if video_end is not None and declared_us - video_end > LENGTH_TOLERANCE_US:
            cut = {"declared_us": declared_us, "ends_at_us": video_end}
        elif not ends and declared_us - tail > LENGTH_TOLERANCE_US:
            cut = {"declared_us": declared_us, "ends_before_us": tail}
        mismatch = _length_mismatch(video_end, audio_end, tail) if audio else None
        if mismatch is not None:
            found.append(DetectionInput(code="audio_video_length_mismatch", details=mismatch))
    if missing:
        cut["missing_bytes"] = missing
    if cut:
        found.append(DetectionInput(code="truncated", details=cut))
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


def _length_mismatch(video_end: int | None, audio_end: int | None, tail: int) -> Details | None:
    """The details when audio and video end too far apart; one that is None ended before
    ``tail``, where the part of the file that was read starts."""
    if video_end is not None and audio_end is not None:
        if abs(video_end - audio_end) > LENGTH_TOLERANCE_US:
            return {"video_ends_at_us": video_end, "audio_ends_at_us": audio_end}
    elif video_end is not None and video_end - tail > LENGTH_TOLERANCE_US:
        return {"video_ends_at_us": video_end, "audio_ends_before_us": tail}
    elif audio_end is not None and audio_end - tail > LENGTH_TOLERANCE_US:
        return {"video_ends_before_us": tail, "audio_ends_at_us": audio_end}
    return None


def unreadable_detections(invalid: bool, missing: int) -> tuple[DetectionInput, ...]:
    """The issues of a file ffprobe could not open: ``invalid`` when it said the data is."""
    found: list[DetectionInput] = []
    if missing:
        found.append(DetectionInput(code="truncated", details={"missing_bytes": missing}))
    if invalid:
        found.append(DetectionInput(code="unreadable"))
    return tuple(found)
