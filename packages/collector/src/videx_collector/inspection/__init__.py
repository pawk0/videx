"""Media inspection: primary stream selection and display dimensions.

Extraction specification (docs/API.md section 12, first item), using ``ffprobe`` JSON:

- Container: ``format.format_name``; a comma-separated list is narrowed by file extension
  (for example ``mov,mp4,...`` with ``.mp4`` gives ``mp4``). When the extension is none of
  them, ``matroska,webm`` is ``matroska`` and ``mov,mp4,...`` is ``mp4``, or ``mov`` when the
  file's ``major_brand`` is QuickTime's (``qt``); any other list gives its first entry.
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
- Scan type: the declared ``field_order`` (``progressive`` → progressive; ``tt``/``bb``/``tb``/
  ``bt`` → interlaced), checked against the decoded frames. A second ``ffprobe`` run decodes
  ``FRAME_SAMPLE_PACKETS`` packets of that same stream at each of ``FRAME_SAMPLE_POINTS`` (the
  start, then fractions of the duration from the format's ``start_time``; the start only when
  the duration is unknown, or when ffprobe cannot seek in the file), drops frames repeated where
  the stretches overlap, and reads each frame's ``interlaced_frame`` flag (set → interlaced;
  clear → progressive, coded as whole frames, as the decoder reports). With no declared order
  (for example an MP4 without a field-order atom), all set → interlaced; all clear →
  progressive; a mix → unknown. With a declared order, the frames must not contradict it,
  since a container's flag (Matroska ``FlagInterlaced``, a QuickTime ``fiel`` atom) can be
  wrong: declared progressive with any interlaced frame, or declared interlaced with every
  frame progressive → unknown. Interlaced streams may code some frames as whole frames, so
  declared interlaced with a mix stays interlaced. No decoded frames, frames without the flag,
  or a failed run leave the declared order, else unknown.
  Unknown is never assumed progressive.

``extension_warning`` compares the container with the filename's extension. It is not part of
the inspection, which the hash cache keeps for a file that is renamed. ``misnamed_message``
says what to rename a file to that has one of the extensions downloaders give by mistake.

The probe checks for detected issues (``videx_collector.detection.probe``) run with the
inspection and are kept with it; one more ffprobe run reads the packets near the end of the
file. When ffprobe refuses the file for its content, ``UnreadableFile`` carries what can still
be said of it. ``scan_timeline`` runs the read checks for skipped and repeated segments
(``videx_collector.detection.read``): the fragment walk of an ISO BMFF file,
and the timestamp-gap check, which lists every packet of the file (and for MPEG-TS reads the
continuity breaks from the same run's debug log), and finds video stored twice in the same
listing. They are not part of the inspection, since the packet listing reads the whole file and
so runs only when the file is read, while it is hashed.
The same listing gives the video stream size (``Timeline.video_bytes``): the sum of the primary
stream's packet sizes, as ffprobe hands them over, so without container overhead.

``metadata`` maps ffprobe's JSON, ``ffprobe`` runs it, and ``packets`` scans every packet;
``inspect`` here puts one file's inspection together.
"""

import contextlib
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from videx_collector.detection.probe import (
    probe_detections,
    tail_start_us,
    unreadable_detections,
)
from videx_collector.detection.structure import missing_bytes
from videx_collector.inspection.ffprobe import (
    FfprobeFailed,
    InspectionError,
    find_ffprobe,
    input_options,
    run_ffprobe,
)
from videx_collector.inspection.metadata import (
    FRAME_SAMPLE_PACKETS,
    MISNAMED_EXTENSIONS,
    UNKNOWN,
    Inspection,
    as_int,
    as_list,
    as_object,
    distinct_frames,
    extension_warning,
    frame_probe_stream,
    frame_sample_intervals,
    from_ffprobe,
    misnamed_message,
    primary_stream,
    scan_type,
)
from videx_collector.inspection.packets import ScanCancelled, scan_timeline
from videx_contracts.detections import DetectionInput

__all__ = [
    "INSPECTION_VERSION",
    "MISNAMED_EXTENSIONS",
    "UNKNOWN",
    "Inspection",
    "InspectionError",
    "ScanCancelled",
    "UnreadableFile",
    "extension_warning",
    "find_ffprobe",
    "inspect",
    "misnamed_message",
    "scan_timeline",
]

# Increase whenever a change in this package can give different results for the same file, so
# inspections remembered in the local hash cache (videx_collector.cache) are made again.
INSPECTION_VERSION = 7
# The end the tail packet read is given, in seconds: later than any packet. ffprobe leaves the
# end fields of a read interval without an end unset (parse_read_interval, FFmpeg 6.1 to 9.1 at
# least), yet its packet loop reads them, so where new memory is not zeroed, as on Windows, an
# open-ended read stops after an arbitrary number of packets and still exits 0 without a word.
TAIL_READ_END_S = 10**12


class UnreadableFile(InspectionError):
    """ffprobe ran but the file's content is damaged; ``detections`` say how."""

    def __init__(self, message: str, detections: tuple[DetectionInput, ...]) -> None:
        super().__init__(message)
        self.detections = detections


def inspect(path: Path, ffprobe: str | None = None, timeout: float = 120.0) -> Inspection:
    """Run ffprobe on one file. Raw output is parsed in memory and never stored. Raises
    ``UnreadableFile`` when the file's content is why it cannot be inspected."""
    executable = find_ffprobe(ffprobe)
    if executable is None:
        raise InspectionError("ffprobe was not found; install FFmpeg or set its path in Settings")
    try:
        data = run_ffprobe(executable, ["-show_format", "-show_streams", "-i", str(path)], timeout)
    except FfprobeFailed as exc:
        missing = 0
        with contextlib.suppress(OSError):
            missing = missing_bytes(path)
        if found := unreadable_detections(exc.invalid, missing):
            raise UnreadableFile(str(exc), found) from exc
        raise
    index = frame_probe_stream(data)
    frames = None
    if index is not None:
        frames = _sample_frames(executable, path, index, frame_sample_intervals(data), timeout)
    inspection = from_ffprobe(data, path, frames)
    detections = _detections(executable, path, data, inspection, frames, timeout)
    if detections is None:
        inspection.warnings.append(
            "The detected-issue checks made with media inspection could not finish; collecting "
            "the file again runs them again."
        )
    return replace(inspection, detections=detections, primary_index=index)


def _sample_frames(
    executable: str, path: Path, index: int, intervals: str, timeout: float
) -> list[object]:
    """Flags of the frames of one stream decoded over ``intervals``; empty when they cannot be
    read. A file ffprobe cannot seek in fails the whole run, so the start is read alone then."""
    for read in dict.fromkeys([intervals, f"%+#{FRAME_SAMPLE_PACKETS}"]):
        try:
            data = run_ffprobe(
                executable,
                [
                    "-select_streams",
                    str(index),
                    "-read_intervals",
                    read,
                    "-show_entries",
                    "frame=pts_time,interlaced_frame",
                    "-i",
                    str(path),
                ],
                timeout,
            )
        except InspectionError:
            continue
        return distinct_frames(as_list(as_object(data).get("frames")))
    return []


def _tail_packets(
    executable: str, path: Path, declared_us: int, container: str | None, timeout: float
) -> list[object] | None:
    """The packets near the end of the file, for the length checks; None when unreadable."""
    start = Decimal(tail_start_us(declared_us)) / 1_000_000
    try:
        data = run_ffprobe(
            executable,
            [
                "-read_intervals",
                f"{start}%{TAIL_READ_END_S}",
                "-show_entries",
                "packet=stream_index,pts_time,dts_time,duration_time",
                *input_options(container),
                "-i",
                str(path),
            ],
            timeout,
        )
    except InspectionError:
        return None
    return as_list(as_object(data).get("packets"))


def _detections(
    executable: str,
    path: Path,
    data: object,
    inspection: Inspection,
    frames: list[object] | None,
    timeout: float,
) -> tuple[DetectionInput, ...] | None:
    stream = primary_stream(data)
    index = None if stream is None else as_int(stream.get("index"))
    declared = inspection.technical.duration_us
    packets = None
    if index is not None and declared is not None:
        packets = _tail_packets(executable, path, declared, inspection.technical.container, timeout)
        if packets is None:
            return None  # The length checks could not run.
    try:
        missing = missing_bytes(path)
    except OSError:
        return None
    # Mixed interlacing is an issue only in a stream that declares no field order: a declared
    # interlaced stream may code some frames whole, and a declared progressive one with
    # interlaced frames already leaves the scan type unknown with a warning.
    if stream is not None and scan_type(stream) is not None:
        frames = None
    return tuple(probe_detections(data, index, declared, packets, frames, missing))
