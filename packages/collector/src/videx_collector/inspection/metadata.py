"""What ffprobe's JSON says of a file, by the extraction specification in the package docstring.

Nothing here runs ffprobe or reads the file.
"""

import math
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import cast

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
_ISO = frozenset({"mp4", "mov", "m4a", "3gp", "3g2", "mj2"})
_MATROSKA = frozenset({"matroska", "webm"})
_MPEG = frozenset({"mpeg", "mpegvideo", "mpegts", "mpegtsraw"})
_MPEGTS = frozenset({"mpegts", "mpegtsraw"})
_ASF = frozenset({"asf", "asf_o"})
# The containers that match each extension, by ffprobe's names. ffprobe does not tell the
# members of a family apart (MP4 and MOV, Matroska and WebM), so neither does the warning; and
# .mpg names any kind of MPEG file, recordings in MPEG-TS included.
EXTENSION_FORMATS: dict[str, frozenset[str]] = {
    ".mp4": _ISO,
    ".m4v": _ISO | {"m4v"},  # Also raw MPEG-4 video.
    ".mov": _ISO,
    ".3gp": _ISO,
    ".mkv": _MATROSKA,
    ".webm": _MATROSKA,
    ".avi": frozenset({"avi"}),
    ".divx": frozenset({"avi"}),
    ".wmv": _ASF,
    ".asf": _ASF,
    ".flv": frozenset({"flv", "live_flv"}),
    ".ts": _MPEGTS,
    ".m2ts": _MPEGTS,
    ".mts": _MPEGTS,
    ".mpg": _MPEG,
    ".mpeg": _MPEG,
    ".vob": frozenset({"mpeg"}),
    ".ogv": frozenset({"ogg"}),
    ".rmvb": frozenset({"rm"}),
}
# What messages call each container, and the extension to suggest for it.
_FORMAT_LABELS: dict[str, tuple[str, str]] = {
    **dict.fromkeys(_ISO, ("MP4 or MOV", ".mp4")),
    **dict.fromkeys(_MATROSKA, ("Matroska or WebM", ".mkv")),
    **dict.fromkeys(_MPEGTS, ("MPEG-TS", ".ts")),
    **dict.fromkeys(_ASF, ("ASF (WMV)", ".wmv")),
    "mpeg": ("MPEG program stream", ".mpg"),
    "avi": ("AVI", ".avi"),
    "flv": ("FLV", ".flv"),
    "ogg": ("Ogg", ".ogv"),
    "rm": ("RealMedia", ".rmvb"),
}
# Extensions some downloaders give a video by mistake, whatever its container. Such a file is
# not collected until it is renamed (``misnamed_message``).
MISNAMED_EXTENSIONS = frozenset({".vid"})
INT64_MAX = 2**63 - 1
# Where in the file the primary stream's frames are sampled for scan type, as fractions of the
# duration, and how many packets are decoded at each point.
FRAME_SAMPLE_POINTS = (Fraction(0), Fraction(1, 5), Fraction(2, 5), Fraction(3, 5), Fraction(4, 5))
FRAME_SAMPLE_PACKETS = 10

type JsonObject = dict[str, object]


@dataclass(frozen=True, slots=True)
class Inspection:
    technical: TechnicalMetadata
    warnings: list[str] = field(default_factory=list[str])
    # Issues the ffprobe checks found; None when they could not run.
    detections: tuple[DetectionInput, ...] | None = None
    # The primary stream's index, for measuring it in the packet scan of the same read. The hash
    # cache does not keep it, since a file from the cache is not scanned.
    primary_index: int | None = field(default=None, compare=False)


UNKNOWN = Inspection(UNKNOWN_TECHNICAL)


def as_object(value: object) -> JsonObject:
    return cast(JsonObject, value) if isinstance(value, dict) else {}


def as_list(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def as_int(value: object) -> int | None:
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
        stream = as_object(raw)
        if stream.get("codec_type") != "video":
            continue
        if as_int(as_object(stream.get("disposition")).get("attached_pic")) == 1:
            continue
        candidates.append(stream)
    for stream in candidates:
        if as_int(as_object(stream.get("disposition")).get("default")) == 1:
            return stream
    return candidates[0] if candidates else None


def primary_stream(data: object) -> JsonObject | None:
    """The primary stream of ``-show_streams`` JSON (see ``select_primary_stream``)."""
    return select_primary_stream(as_list(as_object(data).get("streams")))


def sample_aspect_ratio(stream: JsonObject) -> Fraction | None:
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


def rotation(stream: JsonObject) -> float | None:
    for raw in as_list(stream.get("side_data_list")):
        side = as_object(raw)
        if "rotation" in side:
            value = side["rotation"]
            if isinstance(value, int | float) and not isinstance(value, bool):
                return float(value)
            return None
    tag = as_object(stream.get("tags")).get("rotate")
    if isinstance(tag, str):
        try:
            return float(tag)
        except ValueError:
            return None
    return 0.0


def is_tilted(stream: JsonObject) -> bool:
    """Whether the metadata turns the picture by something else than quarter turns."""
    angle = rotation(stream)
    return angle is not None and angle % 90 != 0


def display_dimensions(stream: JsonObject) -> tuple[int, int] | None:
    width, height = as_int(stream.get("width")), as_int(stream.get("height"))
    if width is None or height is None or width <= 0 or height <= 0:
        return None
    sar = sample_aspect_ratio(stream)
    turned = rotation(stream)
    if sar is None or turned is None:
        return None
    if turned % 90 != 0:
        return None
    display_w = Fraction(width) * sar
    display_h = Fraction(height)
    if int(turned) % 180 != 0:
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
    flags = {as_int(as_object(frame).get("interlaced_frame")) for frame in frames}
    if flags == {1}:
        return "interlaced"
    if flags == {0}:
        return "progressive"
    return None


def resolve_scan_type(
    stream: JsonObject, frames: list[object] | None
) -> tuple[str | None, str | None]:
    """The stream's scan type and a warning when it is unknown: the declared field order,
    checked against the sampled frames' ``interlaced_frame`` flags (see the package docstring)."""
    declared = scan_type(stream)
    flags = [as_int(as_object(frame).get("interlaced_frame")) for frame in frames or []]
    if not flags or not all(flag in (0, 1) for flag in flags):
        if declared is not None:
            return declared, None
        if not flags:
            return None, "Scan type is unknown."
        return None, (
            "Scan type is unknown: the sampled frames do not say whether they are interlaced."
        )
    interlaced = flags.count(1)
    if declared is None:
        sampled = scan_type_from_frames(frames or [])
        if sampled is None:
            return None, (
                "Scan type is unknown: sampled frames are a mix of interlaced and progressive."
            )
        return sampled, None
    if declared == "progressive" and interlaced:
        return None, (
            "Scan type is unknown: the stream is declared progressive, but"
            f" {interlaced} of {len(flags)} sampled frames are interlaced."
        )
    if declared == "interlaced" and not interlaced:
        return None, (
            "Scan type is unknown: the stream is declared interlaced, but"
            f" all {len(flags)} sampled frames are progressive."
        )
    return declared, None


def frame_probe_stream(data: object) -> int | None:
    """Index of the primary stream, whose first frames are sampled for its scan type."""
    stream = primary_stream(data)
    if stream is None:
        return None
    index = as_int(stream.get("index"))
    return index if index is not None and index >= 0 else None


def duration_us(data: object) -> int | None:
    """The file's duration: ``format.duration``, else the primary stream's."""
    root = as_object(data)
    duration = seconds_to_us(as_object(root.get("format")).get("duration"))
    stream = primary_stream(root)
    if duration is None and stream is not None:
        duration = seconds_to_us(stream.get("duration"))
    return duration


def frame_sample_intervals(data: object) -> str:
    """ffprobe ``-read_intervals`` for the scan-type frame sample: ``FRAME_SAMPLE_PACKETS``
    packets at each of ``FRAME_SAMPLE_POINTS``, or at the start only when the duration is
    unknown. ffprobe's interval times are absolute, so they count from ``start_time``."""
    start = f"%+#{FRAME_SAMPLE_PACKETS}"
    duration = duration_us(data)
    if not duration:
        return start
    try:
        offset = Decimal(str(as_object(as_object(data).get("format")).get("start_time")))
    except InvalidOperation:
        offset = Decimal(0)
    if not offset.is_finite():
        offset = Decimal(0)
    points = [start]
    for point in FRAME_SAMPLE_POINTS:
        if point > 0:
            at = offset + Decimal(round_half_up(duration * point)) / 1_000_000
            points.append(f"{at}%+#{FRAME_SAMPLE_PACKETS}")
    return ",".join(points)


def distinct_frames(frames: list[object]) -> list[object]:
    """``frames`` without the ones repeated where sampled stretches overlap, by ``pts_time``;
    frames without one are all kept."""
    seen: set[str] = set()
    kept: list[object] = []
    for frame in frames:
        pts = as_object(frame).get("pts_time")
        if isinstance(pts, str) and pts != "N/A":
            if pts in seen:
                continue
            seen.add(pts)
        kept.append(frame)
    return kept


def container_name(format_name: object, path: Path, major_brand: object = None) -> str | None:
    """The container by the specification in the package docstring; ``major_brand`` is the brand
    an MP4 or MOV file declares."""
    if not isinstance(format_name, str) or not format_name.strip():
        return None
    names = [n.strip() for n in format_name.split(",") if n.strip()]
    if len(names) > 1:
        preferred = EXTENSION_CONTAINERS.get(path.suffix.lower())
        if preferred in names:
            return preferred
        if "matroska" in names:
            return "matroska"
        if "mp4" in names:
            return "mov" if isinstance(major_brand, str) and major_brand.strip() == "qt" else "mp4"
    return names[0] if names else None


def extension_warning(path: Path, container: str | None) -> str | None:
    """A warning when the extension of ``path`` belongs to another container than the file's;
    None when they match, or when either is unknown."""
    extension = path.suffix.lower()
    matching = EXTENSION_FORMATS.get(extension)
    if container is None or matching is None or container in matching:
        return None
    label, _ = _FORMAT_LABELS.get(container, (container, ""))
    return f"The extension {extension} does not match the file's container, which is {label}."


def misnamed_message(path: Path, container: str | None) -> str:
    """Why a file with one of ``MISNAMED_EXTENSIONS`` is not collected, and what to rename it
    to; ``container`` is None when it could not be found out."""
    extension = path.suffix.lower()
    if container in _FORMAT_LABELS:
        label, usual = _FORMAT_LABELS[container]
        return (
            f"Not collected: the file is {label}, saved with the wrong extension {extension}. "
            f"Rename it to {usual} and add it again."
        )
    return (
        f"Not collected: {extension} is not a usual video extension. Rename the file to the one "
        "of its container, such as .mp4 or .mkv, and add it again."
    )


def from_ffprobe(data: object, path: Path, frames: list[object] | None = None) -> Inspection:
    """Map ``-show_format -show_streams`` JSON; ``frames`` are the primary stream's sampled
    frames, checked against its declared ``field_order`` for the scan type."""
    root = as_object(data)
    fmt = as_object(root.get("format"))
    warnings: list[str] = []
    stream = primary_stream(root)
    primary = PrimaryVideo(video_codec=None, width=None, height=None, scan_type=None)
    if stream is None:
        warnings.append("No eligible video stream; codec, dimensions, and scan type are unknown.")
    else:
        codec = stream.get("codec_name")
        dims = display_dimensions(stream)
        if dims is None:
            warnings.append("Display dimensions could not be determined reliably.")
        scan, scan_warning = resolve_scan_type(stream, frames)
        if scan_warning is not None:
            warnings.append(scan_warning)
        primary = PrimaryVideo.model_validate(
            {
                "video_codec": codec if isinstance(codec, str) and codec.strip() else None,
                "width": None if dims is None else dims[0],
                "height": None if dims is None else dims[1],
                "scan_type": scan,
            }
        )
    duration = duration_us(root)
    if duration is None:
        warnings.append("Duration is unknown.")
    bitrate = as_int(fmt.get("bit_rate"))
    if bitrate is not None and not 0 < bitrate <= INT64_MAX:
        bitrate = None
    technical = TechnicalMetadata(
        duration_us=duration,
        container=container_name(
            fmt.get("format_name"), path, as_object(fmt.get("tags")).get("major_brand")
        ),
        primary_video=primary,
        bitrate_bps=bitrate,
    )
    return Inspection(technical, warnings)
