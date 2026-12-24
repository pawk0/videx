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
  than ``LENGTH_TOLERANCE_US`` before the length declared for it, which a cut-off file keeps from
  its header, and no packet of any stream starts that close to the end of the file's duration: a
  cut ends them all. (Where a packet ends proves nothing: a subtitle stored before the cut can
  stay on screen until after it.) The declared length is where the stream itself says it ends
  (the Matroska ``DURATION`` tag, else its ``start_time`` and ``duration``), at most the file's
  duration (``format.duration``, else the stream's), or that duration when the stream does not
  say.
  Details: ``missing_bytes`` for the first; ``declared_us`` and ``ends_at_us`` for the second,
  or, when the part of the file read holds no packet of any stream, ``ends_before_us`` (where
  that part starts) instead of the latter.
- ``audio_missing``: no stream of type ``audio``. No details.
- ``audio_video_length_mismatch``: the last packet of an audio stream and the primary video
  stream's last packet end more than ``LENGTH_TOLERANCE_US`` apart. Every audio stream is
  compared, and the details are those of the one that ends furthest from the video:
  ``video_ends_at_us`` and ``audio_ends_at_us``; when none of its packets is in the part of the
  file read, ``audio_ends_before_us`` (where that part starts) instead of the latter, and
  likewise ``video_ends_before_us`` instead of the former when no video packet is. With several
  audio streams, also ``audio_track`` (which one, counting the audio streams from 1),
  ``audio_tracks`` (how many there are) and ``tracks_apart`` (how many end too far from the
  video). Other video streams are not compared: a second angle or a preview may well be shorter.
- ``mixed_interlacing``: the primary stream declares no field order and the frames sampled for
  its scan type (``videx_collector.inspection``) mix interlaced and progressive ones. Details:
  ``interlaced_frames``, ``sampled_frames``.

Packet ends are found by one more ffprobe run that reads the packets from ``TAIL_US`` before
the declared end (``-read_intervals START%END``, from the keyframe before it to the end of the
file). ``END`` is ``TAIL_READ_END_S`` (``videx_collector.inspection``), later than any packet:
ffprobe reads the end fields of an interval without an end, unset, and where memory is not
zeroed, as on Windows, the read then stops after an arbitrary number of packets. A packet ends
at its ``pts`` (else ``dts``) plus its duration; ends are measured from ``format.start_time``,
except in Matroska, whose duration counts from zero (unless it is shorter than the start time,
as some muxers write it).
Without a declared duration, the length checks have nothing to compare and find nothing.

The probe checks run together or not at all: when the tail packets cannot be read, the
inspection reports none of them (``Inspection.detections`` is None). The exception is a file
ffprobe cannot open, which has only ``unreadable`` and the container's size to go by; its run is
incomplete, so any later run that reads the file replaces it.
"""

from collections.abc import Iterator, Sequence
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


def _index(value: object) -> int | None:
    """A stream index as ffprobe prints it; None when it is not one."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def tail_start_us(declared_us: int) -> int:
    """Where the packet read for the length checks starts."""
    return max(0, declared_us - TAIL_US)


def _packet_times(packets: Sequence[object], start_us: int) -> Iterator[tuple[int, int, int]]:
    """The stream index, start and end of each packet with a time, measured from ``start_us``."""
    for raw in packets:
        packet = _obj(raw)
        index = _index(packet.get("stream_index"))
        if index is None:
            continue
        at = _micros(packet.get("pts_time"))
        if at is None:
            at = _micros(packet.get("dts_time"))
        if at is None:
            continue
        at -= start_us
        yield index, at, at + (_micros(packet.get("duration_time")) or 0)


def stream_ends(packets: Sequence[object], start_us: int) -> dict[int, int]:
    """Each stream's latest packet end among ``packets``, measured from ``start_us``."""
    ends: dict[int, int] = {}
    for index, _, end in _packet_times(packets, start_us):
        ends[index] = max(end, ends.get(index, end))
    return ends


def _origin_us(fmt: JsonObject, declared_us: int) -> int:
    """The timestamp the file's declared duration counts from."""
    start = _micros(fmt.get("start_time")) or 0
    name = fmt.get("format_name")
    if isinstance(name, str) and "matroska" in name and declared_us >= start:
        return 0
    return start


def _clock_us(value: object) -> int | None:
    """A Matroska ``DURATION`` tag, such as ``00:01:30.040000000``, in microseconds."""
    if not isinstance(value, str) or value.count(":") != 2:
        return None
    hours, minutes, seconds = value.strip().split(":")
    micros = _micros(seconds)
    if not hours.isdecimal() or not minutes.isdecimal() or micros is None:
        return None
    return (int(hours) * 60 + int(minutes)) * 60_000_000 + micros


def _stream_length_us(stream: JsonObject, declared_us: int, origin_us: int) -> int:
    """Where the stream itself says it ends, counted like the file's duration; that duration
    when it does not say."""
    tags = _obj(stream.get("tags"))
    # mkvmerge adds the language to the name of a tag.
    length = next((t for k in tags if k.startswith("DURATION") and (t := _clock_us(tags[k]))), None)
    if length is None:
        length = _micros(stream.get("duration"))
        if length:
            length += max(0, (_micros(stream.get("start_time")) or 0) - origin_us)
    return min(length, declared_us) if length and length > 0 else declared_us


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
    audio = [_index(s.get("index")) for s in streams if s.get("codec_type") == "audio"]
    found: list[DetectionInput] = []
    if not audio:
        found.append(DetectionInput(code="audio_missing"))
    cut: Details = {}
    if packets is not None and primary_index is not None and declared_us is not None:
        origin = _origin_us(_obj(root.get("format")), declared_us)
        ends = stream_ends(packets, origin)
        video = next((s for s in streams if s.get("index") == primary_index), {})
        length = _stream_length_us(video, declared_us, origin)
        # A cut ends every stream: one that goes on to the end of the duration rules it out.
        last = max((at for _, at, _ in _packet_times(packets, origin)), default=0)
        cut_off = last < declared_us - LENGTH_TOLERANCE_US
        tail = tail_start_us(declared_us)
        video_end = ends.get(primary_index)
        if video_end is not None and cut_off and length - video_end > LENGTH_TOLERANCE_US:
            cut = {"declared_us": length, "ends_at_us": video_end}
        elif not ends and length - tail > LENGTH_TOLERANCE_US:
            cut = {"declared_us": length, "ends_before_us": tail}
        audio_ends = [None if index is None else ends.get(index) for index in audio]
        mismatch = _furthest_mismatch(video_end, audio_ends, tail)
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


def _furthest_mismatch(
    video_end: int | None, audio_ends: Sequence[int | None], tail: int
) -> Details | None:
    """The details of the audio track, of those ending at ``audio_ends``, that ends furthest from
    the video; None when all end with it."""
    apart = [
        (track, details)
        for track, audio_end in enumerate(audio_ends, 1)
        if (details := _length_mismatch(video_end, audio_end, tail)) is not None
    ]
    if not apart:
        return None
    video = tail if video_end is None else video_end

    def distance(found: tuple[int, Details]) -> int:
        audio_end = audio_ends[found[0] - 1]
        return abs(video - (tail if audio_end is None else audio_end))

    track, details = max(apart, key=distance)
    if len(audio_ends) > 1:
        details |= {
            "audio_track": track,
            "audio_tracks": len(audio_ends),
            "tracks_apart": len(apart),
        }
    return details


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
