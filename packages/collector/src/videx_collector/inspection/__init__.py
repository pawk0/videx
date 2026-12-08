"""Media inspection: primary stream selection and display dimensions.

Extraction specification (docs/API.md section 12, first item), using ``ffprobe`` JSON:

- Container: ``format.format_name``; a comma-separated list is narrowed by file extension
  (for example ``mov,mp4,...`` with ``.mp4`` gives ``mp4``), otherwise its first entry.
- Duration: ``format.duration``, else the selected stream's ``duration``; seconds are
  converted exactly to integer microseconds (half up). Missing or negative means unknown.
- Bitrate: ``format.bit_rate`` (whole file, all streams and overhead); never a stream rate.
- Primary stream: video streams excluding attached pictures (cover art); the first marked
  default in stream order, else the first remaining. Codec, dimensions, and scan type all come
  from that one stream.
- Dimensions: coded ``width``/``height`` scaled horizontally by the sample aspect ratio, then
  swapped for a rotation of ±90/270 degrees (display-matrix side data, else the ``rotate``
  tag). Rotations that are not multiples of 90 leave dimensions unknown. The final values are
  rounded once, half up; nonpositive results are unknown.
- Scan type: ``field_order`` ``progressive`` → progressive; ``tt``/``bb``/``tb``/``bt`` →
  interlaced. Otherwise (for example an MP4 without a field-order atom), a second ``ffprobe``
  run decodes the first ``FRAME_SAMPLE_PACKETS`` packets of that same stream and reads each
  frame's ``interlaced_frame`` flag: all set → interlaced; all clear → progressive (coded as
  whole frames, as the decoder reports); a mix, no decoded frames, or a failed run → unknown.
  Unknown is never assumed progressive.

The ffprobe checks for detected issues (``videx_collector.detection``) run with the inspection
and are kept with it; one more ffprobe run reads the packets near the end of the file.
"""

import json
import math
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import cast

from videx_collector.detection import probe_detections, tail_start_us
from videx_contracts.common import UNKNOWN_TECHNICAL, PrimaryVideo, TechnicalMetadata
from videx_contracts.detections import DetectionInput

INTERLACED_FIELD_ORDERS = frozenset({"tt", "bb", "tb", "bt"})
EXTENSION_CONTAINERS = {
    ".mp4": "mp4",
    ".m4v": "mp4",
    ".mov": "mov",
    ".webm": "webm",
    ".mkv": "matroska",
    ".mka": "matroska",
    ".3gp": "3gp",
}
INT64_MAX = 2**63 - 1
# Increase whenever a change here can give different results for the same file, so inspections
# remembered in the local hash cache (videx_collector.cache) are made again.
INSPECTION_VERSION = 3
# Packets of the primary stream decoded for the frame-flag scan-type fallback.
FRAME_SAMPLE_PACKETS = 30

type JsonObject = dict[str, object]


class InspectionError(Exception):
    """Media inspection failed; the fingerprint can still be collected."""


@dataclass(frozen=True, slots=True)
class Inspection:
    technical: TechnicalMetadata
    warnings: list[str] = field(default_factory=list[str])
    # Issues the ffprobe checks found; None when they could not run.
    detections: tuple[DetectionInput, ...] | None = None


def _obj(value: object) -> JsonObject:
    return cast(JsonObject, value) if isinstance(value, dict) else {}


def _list(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def seconds_to_us(value: object) -> int | None:
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return None
    try:
        seconds = Decimal(str(value))
    except InvalidOperation:
        return None
    if not seconds.is_finite() or seconds < 0:
        return None
    micros = math.floor(seconds * 1_000_000 + Decimal("0.5"))
    return micros if micros <= INT64_MAX else None


def round_half_up(value: Fraction) -> int:
    return math.floor(value + Fraction(1, 2))


def select_primary_stream(streams: list[object]) -> JsonObject | None:
    candidates: list[JsonObject] = []
    for raw in streams:
        stream = _obj(raw)
        if stream.get("codec_type") != "video":
            continue
        if _int(_obj(stream.get("disposition")).get("attached_pic")) == 1:
            continue
        candidates.append(stream)
    for stream in candidates:
        if _int(_obj(stream.get("disposition")).get("default")) == 1:
            return stream
    return candidates[0] if candidates else None


def _sample_aspect_ratio(stream: JsonObject) -> Fraction | None:
    raw = stream.get("sample_aspect_ratio")
    if not isinstance(raw, str) or ":" not in raw:
        return Fraction(1)
    num, _, den = raw.partition(":")
    try:
        n, d = int(num), int(den)
    except ValueError:
        return None
    if n == 0 or d == 0:  # "0:1" means unknown/unspecified; treat as square pixels
        return Fraction(1)
    if n < 0 or d < 0:
        return None
    return Fraction(n, d)


def _rotation(stream: JsonObject) -> float | None:
    for raw in _list(stream.get("side_data_list")):
        side = _obj(raw)
        if "rotation" in side:
            value = side["rotation"]
            if isinstance(value, int | float) and not isinstance(value, bool):
                return float(value)
            return None
    tag = _obj(stream.get("tags")).get("rotate")
    if isinstance(tag, str):
        try:
            return float(tag)
        except ValueError:
            return None
    return 0.0


def display_dimensions(stream: JsonObject) -> tuple[int, int] | None:
    width, height = _int(stream.get("width")), _int(stream.get("height"))
    if width is None or height is None or width <= 0 or height <= 0:
        return None
    sar = _sample_aspect_ratio(stream)
    rotation = _rotation(stream)
    if sar is None or rotation is None:
        return None
    if rotation % 90 != 0:
        return None
    display_w = Fraction(width) * sar
    display_h = Fraction(height)
    if int(rotation) % 180 != 0:
        display_w, display_h = display_h, display_w
    w, h = round_half_up(display_w), round_half_up(display_h)
    if w <= 0 or h <= 0:
        return None
    return (w, h)


def scan_type(stream: JsonObject) -> str | None:
    order = stream.get("field_order")
    if order == "progressive":
        return "progressive"
    if order in INTERLACED_FIELD_ORDERS:
        return "interlaced"
    return None


def scan_type_from_frames(frames: list[object]) -> str | None:
    """Scan type from decoded frames' ``interlaced_frame`` flags; None unless they agree."""
    flags = {_int(_obj(frame).get("interlaced_frame")) for frame in frames}
    if flags == {1}:
        return "interlaced"
    if flags == {0}:
        return "progressive"
    return None


def frame_probe_stream(data: object) -> int | None:
    """Index of the primary stream when its scan type must come from decoded frames."""
    stream = select_primary_stream(_list(_obj(data).get("streams")))
    if stream is None or scan_type(stream) is not None:
        return None
    index = _int(stream.get("index"))
    return index if index is not None and index >= 0 else None


def container_name(format_name: object, path: Path) -> str | None:
    if not isinstance(format_name, str) or not format_name.strip():
        return None
    names = [n.strip() for n in format_name.split(",") if n.strip()]
    if len(names) > 1:
        preferred = EXTENSION_CONTAINERS.get(path.suffix.lower())
        if preferred in names:
            return preferred
        if "matroska" in names:
            return "matroska"
    return names[0] if names else None


def from_ffprobe(data: object, path: Path, frames: list[object] | None = None) -> Inspection:
    """Map ``-show_format -show_streams`` JSON; ``frames`` are the primary stream's sampled
    frames, used only when its ``field_order`` gives no scan type."""
    root = _obj(data)
    fmt = _obj(root.get("format"))
    warnings: list[str] = []
    stream = select_primary_stream(_list(root.get("streams")))
    primary = PrimaryVideo(video_codec=None, width=None, height=None, scan_type=None)
    if stream is None:
        warnings.append("No eligible video stream; codec, dimensions, and scan type are unknown.")
    else:
        codec = stream.get("codec_name")
        dims = display_dimensions(stream)
        if dims is None:
            warnings.append("Display dimensions could not be determined reliably.")
        scan = scan_type(stream)
        if scan is None and frames:
            scan = scan_type_from_frames(frames)
            if scan is None:
                warnings.append(
                    "Scan type is unknown: sampled frames are a mix of interlaced and progressive."
                )
        elif scan is None:
            warnings.append("Scan type is unknown.")
        primary = PrimaryVideo.model_validate(
            {
                "video_codec": codec if isinstance(codec, str) and codec.strip() else None,
                "width": None if dims is None else dims[0],
                "height": None if dims is None else dims[1],
                "scan_type": scan,
            }
        )
    duration = seconds_to_us(fmt.get("duration"))
    if duration is None and stream is not None:
        duration = seconds_to_us(stream.get("duration"))
    if duration is None:
        warnings.append("Duration is unknown.")
    bitrate = _int(fmt.get("bit_rate"))
    if bitrate is not None and not 0 < bitrate <= INT64_MAX:
        bitrate = None
    technical = TechnicalMetadata(
        duration_us=duration,
        container=container_name(fmt.get("format_name"), path),
        primary_video=primary,
        bitrate_bps=bitrate,
    )
    return Inspection(technical, warnings)


def find_ffprobe(configured: str | None = None) -> str | None:
    if configured:
        return configured
    return shutil.which("ffprobe")


def _run_ffprobe(executable: str, args: list[str], timeout: float) -> object:
    try:
        completed = subprocess.run(
            [executable, "-v", "error", "-print_format", "json", *args],
            capture_output=True,
            timeout=timeout,
            check=False,
            # The collector has no console, so on Windows each run would flash a new one.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InspectionError(f"ffprobe could not run: {exc}") from exc
    if completed.returncode != 0:
        raise InspectionError("ffprobe could not read this file")
    try:
        return json.loads(completed.stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise InspectionError("ffprobe returned unreadable output") from exc


def _sample_frames(executable: str, path: Path, index: int, timeout: float) -> list[object]:
    """Flags of the first decoded frames of one stream; empty when they cannot be read."""
    try:
        data = _run_ffprobe(
            executable,
            [
                "-select_streams",
                str(index),
                "-read_intervals",
                f"%+#{FRAME_SAMPLE_PACKETS}",
                "-show_entries",
                "frame=interlaced_frame",
                "-i",
                str(path),
            ],
            timeout,
        )
    except InspectionError:
        return []
    return _list(_obj(data).get("frames"))


def _tail_packets(
    executable: str, path: Path, declared_us: int, timeout: float
) -> list[object] | None:
    """The packets near the end of the file, for the length checks; None when unreadable."""
    start = Decimal(tail_start_us(declared_us)) / 1_000_000
    try:
        data = _run_ffprobe(
            executable,
            [
                "-read_intervals",
                f"{start}%",
                "-show_entries",
                "packet=stream_index,pts_time,dts_time,duration_time",
                "-i",
                str(path),
            ],
            timeout,
        )
    except InspectionError:
        return None
    return _list(_obj(data).get("packets"))


def _detections(
    executable: str,
    path: Path,
    data: object,
    inspection: Inspection,
    frames: list[object] | None,
    timeout: float,
) -> tuple[DetectionInput, ...] | None:
    stream = select_primary_stream(_list(_obj(data).get("streams")))
    index = None if stream is None else _int(stream.get("index"))
    declared = inspection.technical.duration_us
    packets = None
    if index is not None and declared is not None:
        packets = _tail_packets(executable, path, declared, timeout)
        if packets is None:
            return None  # The length checks could not run.
    return tuple(probe_detections(data, index, declared, packets, frames))


def inspect(path: Path, ffprobe: str | None = None, timeout: float = 120.0) -> Inspection:
    """Run ffprobe on one file. Raw output is parsed in memory and never stored."""
    executable = find_ffprobe(ffprobe)
    if executable is None:
        raise InspectionError("ffprobe was not found; install FFmpeg or set its path")
    data = _run_ffprobe(executable, ["-show_format", "-show_streams", "-i", str(path)], timeout)
    index = frame_probe_stream(data)
    frames = None if index is None else _sample_frames(executable, path, index, timeout)
    inspection = from_ffprobe(data, path, frames)
    return replace(
        inspection, detections=_detections(executable, path, data, inspection, frames, timeout)
    )


UNKNOWN = Inspection(UNKNOWN_TECHNICAL)
