"""Keep video-compare from tilting a picture (docs/DESIGN.md "Comparing local copies").

A video's metadata can hold an angle to turn the picture by when it is shown. Phones write quarter
turns, which every player follows. Some files hold another angle, such as 18 degrees, which players
ignore, but video-compare tilts the picture by it. Others hold a matrix of zeros, which has no
angle: ffprobe calls it 0, but video-compare makes a number of it that also tilts the picture by
some 18 degrees. It can only be told to leave out all its automatic filters, for both files. So it
is, and given the others as filters of its own: the same ones, in the same order, as its
``VideoFilterer`` adds. Tone mapping is not among those left out.
"""

from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path

from videx_collector.comparing import can_filter
from videx_collector.inspection.ffprobe import InspectionError, run_ffprobe
from videx_collector.inspection.metadata import (
    INTERLACED_FIELD_ORDERS,
    JsonObject,
    as_list,
    as_object,
    is_tilted,
    primary_stream,
    rotation,
    sample_aspect_ratio,
)

PROBE_TIMEOUT_S = 3.0  # The window waits for it. A file is left to the viewer when it is slower.
ENTRIES = (
    "stream=codec_type,sample_aspect_ratio,field_order,color_space,color_range,r_frame_rate"
    ":stream_disposition=default,attached_pic:stream_side_data=rotation,displaymatrix"
)
NEARLY = 1  # Degrees an angle may be off a quarter turn to be meant as one: ffprobe cuts decimals.
TURNS = {90: ["transpose=clock"], 180: ["hflip", "vflip"], 270: ["transpose=cclock"]}
SAME_RATE = Fraction(9995, 10000)  # Rates closer than this are left as they are.


def upright(
    argv: Sequence[str], ffprobe: str | None, left: Path, right: Path
) -> tuple[str, str] | None:
    """Filters for the left and the right file that replace the viewer's automatic ones; None when
    those tilt neither picture, or cannot be replaced."""
    if ffprobe is None or not can_filter(argv):
        return None
    streams: list[JsonObject] = []
    for path in (left, right):
        try:
            report = run_ffprobe(ffprobe, ["-show_entries", ENTRIES, str(path)], PROBE_TIMEOUT_S)
        except InspectionError:
            return None
        stream = primary_stream(report)
        if stream is None:
            return None
        streams.append(stream)
    a, b = streams
    return (_filters(a, b), _filters(b, a)) if _tilts(a) or _tilts(b) else None


def _tilts(stream: JsonObject) -> bool:
    """Whether the viewer would tilt the picture."""
    return is_tilted(stream) or any(
        _has_no_angle(as_object(side).get("displaymatrix"))
        for side in as_list(stream.get("side_data_list"))
    )


def _has_no_angle(matrix: object) -> bool:
    """Whether FFmpeg finds no angle in a display matrix: it scales the width or height to 0.

    ffprobe prints it in three lines, each with a line number and three whole numbers."""
    if not isinstance(matrix, str):
        return False
    rows = [line.partition(":")[2].split() for line in matrix.strip().splitlines()]
    if len(rows) != 3 or any(len(row) != 3 for row in rows):
        return False
    return any(rows[0][column] == rows[1][column] == "0" for column in (0, 1))


def quarter_turn(stream: JsonObject) -> int:
    """How far to turn the picture clockwise, in degrees: 0 for an angle that is no quarter turn."""
    angle = -(rotation(stream) or 0) % 360
    nearest = round(angle / 90) * 90
    return nearest % 360 if abs(angle - nearest) <= NEARLY else 0


def _is_interlaced(stream: JsonObject) -> bool:
    return stream.get("field_order") in INTERLACED_FIELD_ORDERS


def _shown_rate(stream: JsonObject) -> Fraction:
    """Frames per second once deinterlaced, which gives a frame per field; 0 when unknown."""
    try:
        rate = Fraction(str(stream.get("r_frame_rate")))
    except ValueError, ZeroDivisionError:
        return Fraction(0)
    return rate * 2 if _is_interlaced(stream) else rate


def _filters(stream: JsonObject, other: JsonObject) -> str:
    filters: list[str] = []
    if _is_interlaced(stream):
        filters.append("bwdif")
    shape = sample_aspect_ratio(stream) or 1
    if shape != 1:
        filters.append("scale=iw*sar:ih" if shape > 1 else "scale=iw:ih/sar")
    rate = _shown_rate(other)
    if _shown_rate(stream) < rate * SAME_RATE:
        filters.append(f"fps={rate.numerator}/{rate.denominator}")
    filters += TURNS.get(quarter_turn(stream), [])
    unknown = (None, "unknown")
    assumed = [
        value
        for key, value in (("color_space", "colorspace=bt709"), ("color_range", "range=tv"))
        if stream.get(key) in unknown
    ]
    if assumed:
        filters.append("setparams=" + ":".join(assumed))
    return ",".join(filters)
