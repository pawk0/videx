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

The probe checks for detected issues (``videx_collector.detection.probe``) run with the
inspection and are kept with it; one more ffprobe run reads the packets near the end of the
file. When ffprobe refuses the file for its content, ``UnreadableFile`` carries what can still
be said of it. ``scan_timeline`` runs the read checks for skipped segments
(``videx_collector.detection.read``): the fragment walk of an ISO BMFF file,
and the timestamp-gap check, which lists every packet of the file (and for MPEG-TS reads the
continuity breaks from the same run's debug log). They are not part of the
inspection, since the packet listing reads the whole file and so runs only after a full read.
The same listing gives the video stream size (``Timeline.video_bytes``): the sum of the primary
stream's packet sizes, as ffprobe hands them over, so without container overhead.
"""

import contextlib
import json
import math
import os
import shutil
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import IO, cast

from videx_collector.detection.probe import (
    probe_detections,
    tail_start_us,
    unreadable_detections,
)
from videx_collector.detection.read import (
    Continuity,
    ContinuityLog,
    Fragments,
    Gaps,
    GapScan,
    Reach,
    Timeline,
    read_fragments,
)
from videx_collector.detection.structure import missing_bytes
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
INSPECTION_VERSION = 6
# Where in the file the primary stream's frames are sampled for scan type, as fractions of the
# duration, and how many packets are decoded at each point.
FRAME_SAMPLE_POINTS = (Fraction(0), Fraction(1, 5), Fraction(2, 5), Fraction(3, 5), Fraction(4, 5))
FRAME_SAMPLE_PACKETS = 10
# The end the tail packet read is given, in seconds: later than any packet. ffprobe leaves the
# end fields of a read interval without an end unset (parse_read_interval, FFmpeg 6.1 to 9.1 at
# least), yet its packet loop reads them, so where new memory is not zeroed, as on Windows, an
# open-ended read stops after an arbitrary number of packets and still exits 0 without a word.
TAIL_READ_END_S = 10**12
# Where ffprobe writes its report: standard output, through FFmpeg's own output, which ffprobe
# flushes and closes before it exits. Printed the default way, the end of the report (the
# closing brackets after the last section) waits in the C runtime's buffer for the flush at
# exit. On Windows that flush is sometimes lost, more often on a busy computer, when FFmpeg's
# libraries load GLib's GIO (conda-forge's FFmpeg 9.1 does, through librsvg): GIO's thread
# that reads the registry is still working at exit, and the process ends while its libraries
# are unloaded, before the flush, with exit code 0 and the JSON cut short.
FFPROBE_OUTPUT = ("-o", "pipe:1")
# How long ffprobe gets to exit once its report is complete (and nothing went to stderr), before
# it is killed and the report used. On Windows ffprobe sometimes never exits: when it exits,
# Windows ends its other threads first, and KernelBase, unloading, then waits forever on the
# one-time setup of its table for listing HKEY_CLASSES_ROOT (gClassesEnumTableInit) if one of
# those threads had started it: GIO's thread that reads the registry, in FFmpeg builds that
# load GIO (conda-forge's 9.1 does, through librsvg). By then the report is complete, since
# FFPROBE_OUTPUT writes and closes it before ffprobe's main returns.
FFPROBE_EXIT_GRACE_S = 5.0
# How often a running ffprobe is checked, and how long it gets to go once killed.
FFPROBE_POLL_S = 0.2
FFPROBE_KILL_WAIT_S = 10.0
# Containers in the ISO BMFF family, which can be fragmented MP4 without timestamps per fragment.
ISO_CONTAINERS = frozenset({"mp4", "mov", "m4a", "3gp", "3g2", "mj2"})
# The timestamp-gap scan reads the whole file, so its time limit grows with the file's size.
GAP_SCAN_BASE_TIMEOUT = 120.0
GAP_SCAN_MIN_RATE = 4 * 1024 * 1024  # bytes per second
# Packet lines read between progress reports.
GAP_SCAN_REPORT_EVERY = 2048
# What ffprobe says of a file whose content it cannot use (AVERROR_INVALIDDATA), rather than of
# one it could not get at, or of a broken installation.
INVALID_DATA = b"Invalid data found when processing input"
# How far the MPEG-TS demuxer looks for the next packet after damage, as an input option: the
# largest it takes. By default it gives up after 64 KiB, and ffprobe still exits 0, so a
# zero-filled piece of a download would end the listing there without a word.
MPEGTS_INPUT = ("-resync_size", str(2**31 - 1))

type JsonObject = dict[str, object]


class InspectionError(Exception):
    """Media inspection failed; the fingerprint can still be collected."""


class UnreadableFile(InspectionError):
    """ffprobe ran but the file's content is damaged; ``detections`` say how."""

    def __init__(self, message: str, detections: tuple[DetectionInput, ...]) -> None:
        super().__init__(message)
        self.detections = detections


class _FfprobeFailed(InspectionError):
    """ffprobe ran and refused the file; ``invalid`` when it said the data is."""

    def __init__(self, invalid: bool) -> None:
        super().__init__("ffprobe could not read this file")
        self.invalid = invalid


class ScanCancelled(Exception):
    """The caller cancelled the timestamp-gap scan."""


@dataclass(frozen=True, slots=True)
class Inspection:
    technical: TechnicalMetadata
    warnings: list[str] = field(default_factory=list[str])
    # Issues the ffprobe checks found; None when they could not run.
    detections: tuple[DetectionInput, ...] | None = None
    # The primary stream's index, for measuring it in the packet scan of the same read. The hash
    # cache does not keep it, since a file from the cache is not scanned.
    primary_index: int | None = field(default=None, compare=False)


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


def resolve_scan_type(
    stream: JsonObject, frames: list[object] | None
) -> tuple[str | None, str | None]:
    """The stream's scan type and a warning when it is unknown: the declared field order,
    checked against the sampled frames' ``interlaced_frame`` flags (see the module docstring)."""
    declared = scan_type(stream)
    flags = [_int(_obj(frame).get("interlaced_frame")) for frame in frames or []]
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
    stream = select_primary_stream(_list(_obj(data).get("streams")))
    if stream is None:
        return None
    index = _int(stream.get("index"))
    return index if index is not None and index >= 0 else None


def duration_us(data: object) -> int | None:
    """The file's duration: ``format.duration``, else the primary stream's."""
    root = _obj(data)
    duration = seconds_to_us(_obj(root.get("format")).get("duration"))
    stream = select_primary_stream(_list(root.get("streams")))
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
        offset = Decimal(str(_obj(_obj(data).get("format")).get("start_time")))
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
        pts = _obj(frame).get("pts_time")
        if isinstance(pts, str) and pts != "N/A":
            if pts in seen:
                continue
            seen.add(pts)
        kept.append(frame)
    return kept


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
    frames, checked against its declared ``field_order`` for the scan type."""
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


class _PipeReader:
    """Reads a pipe on a thread of its own, so a process never waits on a full pipe and what it
    wrote so far can be looked at while it runs."""

    def __init__(self, pipe: IO[bytes] | None) -> None:
        self.chunks: list[bytes] = []
        self.changed = time.monotonic()  # When the last bytes came.
        self._thread = threading.Thread(target=self._read, args=(pipe,), daemon=True)
        self._thread.start()

    def _read(self, pipe: IO[bytes] | None) -> None:
        if pipe is None:
            return
        with pipe:
            while chunk := os.read(pipe.fileno(), 65536):
                self.chunks.append(chunk)
                self.changed = time.monotonic()

    def data(self) -> bytes:
        return b"".join(self.chunks)

    def closed(self, timeout: float) -> bool:
        """Whether the pipe is closed (end of file), waiting up to ``timeout`` seconds."""
        self._thread.join(max(0.0, timeout))
        return not self._thread.is_alive()


@dataclass(frozen=True, slots=True)
class FfprobeRun:
    # None when ffprobe was killed after its report was complete, as it did not exit.
    returncode: int | None
    stdout: bytes
    stderr: bytes


def _parses(data: bytes) -> bool:
    try:
        json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return False
    return True


def _ffprobe_process(argv: list[str], timeout: float) -> FfprobeRun:
    """Run ffprobe as ``subprocess.run`` with ``capture_output`` would, but once its report is
    complete and stderr empty, give it ``FFPROBE_EXIT_GRACE_S`` to exit, then kill it and keep
    the report (see ``FFPROBE_EXIT_GRACE_S``). Raises ``subprocess.TimeoutExpired`` after
    ``timeout`` seconds in all, and ``OSError`` when it cannot start."""
    process = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # The collector has no console, so on Windows each run would flash a new one.
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out, err = _PipeReader(process.stdout), _PipeReader(process.stderr)
    deadline = time.monotonic() + timeout
    tried = -1  # How much of the output was last tried as a complete report.
    try:
        while True:
            try:
                returncode = process.wait(FFPROBE_POLL_S)
            except subprocess.TimeoutExpired:
                pass
            else:
                # At least a moment for the pipes, even for a run that ended at the deadline.
                left = max(deadline - time.monotonic(), 1.0)
                if out.closed(left) and err.closed(left):
                    return FfprobeRun(returncode, out.data(), err.data())
                raise subprocess.TimeoutExpired(argv, timeout)
            now = time.monotonic()
            if now >= deadline:
                raise subprocess.TimeoutExpired(argv, timeout)
            size = sum(map(len, out.chunks))
            if now - out.changed >= FFPROBE_EXIT_GRACE_S and not err.chunks and size != tried:
                tried = size
                data = out.data()
                if _parses(data):
                    return FfprobeRun(None, data, b"")
    finally:
        if process.poll() is None:
            process.kill()
            # One that outlives this is left behind; its pipes close when it finally goes.
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(FFPROBE_KILL_WAIT_S)


def _run_ffprobe(executable: str, args: list[str], timeout: float) -> object:
    argv = [executable, "-v", "error", "-print_format", "json", *FFPROBE_OUTPUT, *args]
    try:
        completed = _ffprobe_process(argv, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InspectionError(f"ffprobe could not run: {exc}") from exc
    if completed.returncode not in (0, None):
        raise _FfprobeFailed(INVALID_DATA in completed.stderr)
    try:
        return json.loads(completed.stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise InspectionError("ffprobe returned unreadable output") from exc


def _sample_frames(
    executable: str, path: Path, index: int, intervals: str, timeout: float
) -> list[object]:
    """Flags of the frames of one stream decoded over ``intervals``; empty when they cannot be
    read. A file ffprobe cannot seek in fails the whole run, so the start is read alone then."""
    for read in dict.fromkeys([intervals, f"%+#{FRAME_SAMPLE_PACKETS}"]):
        try:
            data = _run_ffprobe(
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
        return distinct_frames(_list(_obj(data).get("frames")))
    return []


def _input_options(container: str | None) -> tuple[str, ...]:
    return MPEGTS_INPUT if container == "mpegts" else ()


def _tail_packets(
    executable: str, path: Path, declared_us: int, container: str | None, timeout: float
) -> list[object] | None:
    """The packets near the end of the file, for the length checks; None when unreadable."""
    start = Decimal(tail_start_us(declared_us)) / 1_000_000
    try:
        data = _run_ffprobe(
            executable,
            [
                "-read_intervals",
                f"{start}%{TAIL_READ_END_S}",
                "-show_entries",
                "packet=stream_index,pts_time,dts_time,duration_time",
                *_input_options(container),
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


def inspect(path: Path, ffprobe: str | None = None, timeout: float = 120.0) -> Inspection:
    """Run ffprobe on one file. Raw output is parsed in memory and never stored. Raises
    ``UnreadableFile`` when the file's content is why it cannot be inspected."""
    executable = find_ffprobe(ffprobe)
    if executable is None:
        raise InspectionError("ffprobe was not found; install FFmpeg or set its path")
    try:
        data = _run_ffprobe(executable, ["-show_format", "-show_streams", "-i", str(path)], timeout)
    except _FfprobeFailed as exc:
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


def _time_us(value: str | None) -> int | None:
    """``pts_time``-style seconds in integer microseconds; None when absent or not a number.

    A float keeps microseconds exactly for any length of video, and parses far faster than
    ``Decimal``, which matters for the hundreds of thousands of packets of a long file."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return round(seconds * 1_000_000) if math.isfinite(seconds) else None


class _Watchdog:
    """Kills a process when the caller cancels or a time limit passes, even while the process
    prints nothing; ``reason`` then says which."""

    def __init__(
        self, process: subprocess.Popen[bytes], limit: float, cancelled: Callable[[], bool] | None
    ) -> None:
        self.reason: str | None = None
        self._process = process
        self._deadline = time.monotonic() + limit
        self._cancelled = cancelled
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        while not self._stop.wait(0.2):
            if self._cancelled is not None and self._cancelled():
                self.reason = "cancelled"
            elif time.monotonic() > self._deadline:
                self.reason = "timeout"
            else:
                continue
            self._process.kill()
            return

    def close(self) -> None:
        self._stop.set()
        self._thread.join()


def _read_packets(
    lines: Iterable[bytes],
    scan: GapScan,
    stream_bytes: Counter[int],
    reach: Reach,
    size: int,
    progress: Callable[[int], None] | None,
    cancelled: Callable[[], bool] | None,
) -> bool:
    """Feed ffprobe's packet lines to ``scan`` and add up each audio and video stream's packet
    sizes in ``stream_bytes``, and note in ``reach`` how far every packet came; False when
    cancelled before the end."""
    for count, raw in enumerate(lines, 1):
        text = raw.decode("ascii", "replace").strip()
        fields = dict(part.split("=", 1) for part in text.split("|") if "=" in part)
        stream = fields.get("stream_index", "")
        pts, dts = _time_us(fields.get("pts_time")), _time_us(fields.get("dts_time"))
        size_text, position = fields.get("size", ""), fields.get("pos", "")
        packet_size = int(size_text) if size_text.isdigit() else 0
        if fields.get("codec_type") in ("audio", "video") and stream.isdigit():
            scan.feed(int(stream), pts, dts, "C" in fields.get("flags", ""))
            stream_bytes[int(stream)] += packet_size
        reach.feed(
            int(position) if position.isdigit() else None,
            packet_size,
            pts if pts is not None else dts,
        )
        if count % GAP_SCAN_REPORT_EVERY == 0:
            if cancelled is not None and cancelled():
                return False
            if progress is not None:
                progress(min(reach.end_byte, size))
    return True


def scan_timeline(
    path: Path,
    container: str | None,
    ffprobe: str | None = None,
    progress: Callable[[int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    primary_index: int | None = None,
    declared_us: int | None = None,
) -> Timeline:
    """The read checks for skipped segments (``videx_collector.detection.read``): the fragment
    walk of an ISO BMFF file, then the timestamp-gap check, which lists every packet of the file
    and, for MPEG-TS (``container`` ``mpegts``), logs the breaks in its continuity counters.

    ``container``, ``primary_index`` and ``declared_us`` (the duration) are the inspection's; the
    size of the stream with that index is measured from the same packets. ``progress`` gets how
    far into the file (in bytes) the packets reached. The timeline's ``gaps`` is None when the
    timestamp check cannot run: no ffprobe, ffprobe failed, stopped before the end or ran out of
    time, or fragmented MP4 without ``tfdt``; and both are None when the file's boxes could not
    be read. Raises ``ScanCancelled`` when ``cancelled``."""
    if cancelled is not None and cancelled():
        raise ScanCancelled("cancelled")
    try:
        fragments = read_fragments(path) if container in ISO_CONTAINERS else Fragments()
    except OSError:
        return Timeline()
    executable = find_ffprobe(ffprobe)
    if executable is None:
        return Timeline(None, fragments)
    scan = _scan_packets(path, executable, container, declared_us, progress, cancelled)
    return Timeline(
        # Where the fragments hide gaps, finding none says nothing.
        None if fragments.hides_gaps else scan.gaps,
        fragments,
        scan.continuity,
        None if primary_index is None else scan.stream_bytes.get(primary_index) or None,
    )


@dataclass(frozen=True, slots=True)
class _PacketScan:
    gaps: Gaps | None = None
    continuity: Continuity = field(default_factory=Continuity)
    stream_bytes: dict[int, int] = field(default_factory=dict[int, int])


def _scan_packets(
    path: Path,
    executable: str,
    container: str | None,
    declared_us: int | None,
    progress: Callable[[int], None] | None,
    cancelled: Callable[[], bool] | None,
) -> _PacketScan:
    """The timestamp-gap check, the size of each audio and video stream and, for MPEG-TS, the
    continuity counters from the same run's debug log. When ffprobe failed, stopped early or ran
    out of time, gaps are None and no size is given; the breaks it logged until then still
    count."""
    mpegts = container == "mpegts"
    try:
        size = path.stat().st_size
        process = subprocess.Popen(
            [
                executable,
                "-v",
                "debug" if mpegts else "error",
                "-show_entries",
                "packet=codec_type,stream_index,pts_time,dts_time,size,pos,flags",
                "-of",
                "compact=p=0",
                *_input_options(container),
                "-i",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if mpegts else subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return _PacketScan()
    scan = GapScan()
    stream_bytes = Counter[int]()
    reach = Reach()
    counter = ContinuityLog()
    # Some parsers (HEVC's) log a line or two per frame at debug level, so the log is read as it
    # comes, keeping only the counts, and ffprobe never waits on a full pipe.
    reader = None
    if process.stderr is not None:
        reader = threading.Thread(target=_read_log, args=(process.stderr, counter), daemon=True)
        reader.start()
    watchdog = _Watchdog(process, GAP_SCAN_BASE_TIMEOUT + size / GAP_SCAN_MIN_RATE, cancelled)
    with process:  # Closes the pipes and waits for ffprobe.
        assert process.stdout is not None
        finished = _read_packets(
            process.stdout, scan, stream_bytes, reach, size, progress, cancelled
        )
        if not finished:
            process.kill()
        if reader is not None:
            reader.join()  # The log ends when ffprobe exits.
    watchdog.close()
    if not finished or watchdog.reason == "cancelled":
        raise ScanCancelled("cancelled")
    breaks = counter.breaks()
    continuity = Continuity(breaks, scan.first_corrupt_us()) if breaks else Continuity()
    if (
        watchdog.reason is not None
        or process.returncode != 0
        or reach.stopped_early(size, declared_us)
    ):
        # An unfinished listing could miss a gap, and its sizes are too small.
        return _PacketScan(continuity=continuity)
    if progress is not None:
        progress(size)
    return _PacketScan(scan.result(), continuity, dict(stream_bytes))


def _read_log(lines: Iterable[bytes], counter: ContinuityLog) -> None:
    for line in lines:
        counter.feed(line)


UNKNOWN = Inspection(UNKNOWN_TECHNICAL)
