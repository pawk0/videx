"""Reading local files: BLAKE3 fingerprints, change checks, and what ffprobe says about them.

ffprobe's JSON is validated into the small models below; a value of an unexpected type becomes
unknown, never a wrong value. Dimensions are display dimensions: the coded size
scaled by the sample aspect ratio and turned by any rotation of a multiple of 90 degrees. The
scan type comes from the stream's field order, or else from the flags of its first decoded
frames when they all agree; it is never guessed.
"""

import json
import math
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Annotated

import blake3
from pydantic import BaseModel, Field, ValidationError, ValidatorFunctionWrapHandler, WrapValidator

from videx.wire import INT64_MAX, Fingerprint, ScanType, Technical

VIDEO_EXTENSIONS = frozenset(
    ".mkv .mp4 .m4v .mov .webm .avi .wmv .flv .ts .m2ts .mts .mpg .mpeg .vob .ogv .3gp .rmvb"  # noqa: SIM905
    " .asf .divx".split()
)
CHUNK_SIZE = 16 * 1024 * 1024
# Raise when inspecting the same file could give a different result, so cached ones are redone.
INSPECTION_VERSION = 3
FRAME_SAMPLE_PACKETS = 30
_CONTAINERS = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".webm": "webm", ".mkv": "matroska"}


class MediaError(Exception):
    """The file could not be read, or changed while it was read."""


class CancelledError(Exception):
    """Reading stopped because the person cancelled."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Identity, size and modification time: compared before acting on a file again."""

    device: int
    inode: int
    size: int
    mtime_ns: int

    @classmethod
    def of(cls, path: Path) -> Snapshot:
        st = path.stat()
        return cls(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    def matches(self, path: Path) -> bool:
        try:
            return Snapshot.of(path) == self
        except OSError:
            return False


def fingerprint(
    path: Path, progress: Callable[[int, int], None], cancelled: Callable[[], bool]
) -> tuple[Fingerprint, Snapshot]:
    """Hash the whole file, refusing a result if the file changed while it was read."""
    try:
        before = Snapshot.of(path)
        hasher = blake3.blake3(max_threads=blake3.blake3.AUTO)
        done = 0
        with path.open("rb") as handle:
            while chunk := handle.read(CHUNK_SIZE):
                hasher.update(chunk)
                done += len(chunk)
                progress(done, before.size)
                if cancelled():
                    raise CancelledError
        after = Snapshot.of(path)
    except OSError as error:
        raise MediaError(f"it could not be read: {error.strerror or error}") from error
    if before != after or done != after.size:
        raise MediaError("it changed while it was read; try again")
    return Fingerprint(full_hash=hasher.hexdigest(), byte_size=done), after


# ---------------------------------------------------------------- ffprobe


def _or_none(value: object, handler: ValidatorFunctionWrapHandler) -> object:
    try:
        return handler(value)
    except ValidationError:
        return None


Int = Annotated[int | None, WrapValidator(_or_none)]
Float = Annotated[float | None, WrapValidator(_or_none)]
Text = Annotated[str | None, WrapValidator(_or_none)]
_INTERLACED = ("tt", "bb", "tb", "bt")


class _Disposition(BaseModel):
    default: Int = 0
    attached_pic: Int = 0


class _SideData(BaseModel):
    rotation: Float = None


class _Stream(BaseModel):
    index: int = 0
    codec_type: Text = None
    codec_name: Text = None
    width: Int = None
    height: Int = None
    sample_aspect_ratio: Text = None
    field_order: Text = None
    duration: Text = None
    disposition: _Disposition = _Disposition()
    side_data_list: list[_SideData] = []
    tags: dict[str, str] = {}


class _Format(BaseModel):
    format_name: str = ""
    duration: Text = None
    bit_rate: Int = None


class _Frame(BaseModel):
    interlaced_frame: Int = None


class Probe(BaseModel):
    streams: list[_Stream] = []
    container: _Format = Field(_Format(), alias="format")
    frames: list[_Frame] = []


def _primary(streams: list[_Stream]) -> _Stream | None:
    """The video stream a player shows: the default one, else the first (never cover art)."""
    videos = [s for s in streams if s.codec_type == "video" and not s.disposition.attached_pic]
    return next((s for s in videos if s.disposition.default), videos[0] if videos else None)


def _rotation(stream: _Stream) -> float | None:
    for side in stream.side_data_list:
        if side.rotation is not None:
            return side.rotation
    try:
        return float(stream.tags.get("rotate", "0"))
    except ValueError:
        return None


def _aspect(stream: _Stream) -> Fraction | None:
    """The sample aspect ratio; ``0:1`` or none means square pixels."""
    num, _, den = (stream.sample_aspect_ratio or "1:1").partition(":")
    if not (num.isdigit() and den.isdigit()):
        return None
    return Fraction(int(num), int(den)) if int(num) and int(den) else Fraction(1)


def _dimensions(stream: _Stream) -> tuple[int, int] | None:
    rotation, aspect = _rotation(stream), _aspect(stream)
    if not (stream.width and stream.height and stream.width > 0 and stream.height > 0):
        return None
    if aspect is None or rotation is None or rotation % 90:
        return None
    width, height = math.floor(stream.width * aspect + Fraction(1, 2)), stream.height
    if int(rotation) % 180:
        width, height = height, width
    return (width, height) if width > 0 else None


def _scan(stream: _Stream, frames: list[_Frame]) -> ScanType | None:
    """From the field order; else from sampled frames, when every one says the same."""
    order, flags = stream.field_order, {f.interlaced_frame for f in frames}
    if order == "progressive" or (order not in _INTERLACED and flags == {0}):
        return "progressive"
    if order in _INTERLACED or flags == {1}:
        return "interlaced"
    return None


def _micros(seconds: str | None) -> int | None:
    try:
        value = Decimal(seconds or "nan")
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    micros = math.floor(value * 1_000_000 + Decimal("0.5"))
    return micros if micros <= INT64_MAX else None


def _container(names: str, path: Path) -> str | None:
    """``mov,mp4,m4a`` narrowed by the file's extension; otherwise the first name."""
    listed = [n for n in names.split(",") if n]
    preferred = _CONTAINERS.get(path.suffix.lower())
    return preferred if preferred in listed else next(iter(listed), None)


def technical(probe: Probe, path: Path) -> tuple[Technical, list[str]]:
    """What the probe shows, and a warning for each value it leaves unknown."""
    stream = _primary(probe.streams)
    dims = None if stream is None else _dimensions(stream)
    scan = None if stream is None else _scan(stream, probe.frames)
    duration = _micros(probe.container.duration) or _micros(stream.duration if stream else None)
    bitrate = probe.container.bit_rate
    found = Technical(
        duration_us=duration,
        container=_container(probe.container.format_name, path),
        video_codec=stream.codec_name if stream else None,
        width=dims[0] if dims else None,
        height=dims[1] if dims else None,
        scan_type=scan,
        bitrate_bps=bitrate if bitrate and 0 < bitrate <= INT64_MAX else None,
    )
    unknown = {
        "No video stream was found.": stream is None,
        "The display dimensions are unknown.": stream is not None and dims is None,
        "The scan type is unknown.": stream is not None and scan is None,
        "The duration is unknown.": duration is None,
    }
    return found, [warning for warning, applies in unknown.items() if applies]


def _ffprobe(executable: str, args: list[str]) -> Probe:
    try:
        done = subprocess.run(
            [executable, "-v", "error", "-print_format", "json", *args],
            capture_output=True,
            timeout=120,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # No console on Windows.
        )
        return Probe.model_validate(json.loads(done.stdout))
    except (OSError, subprocess.SubprocessError, ValueError) as error:  # ValidationError too
        raise MediaError(f"ffprobe could not read it ({type(error).__name__})") from error


def inspect(path: Path, ffprobe: str = "") -> tuple[Technical, list[str]]:
    """Run ffprobe on the file, sampling frames only when the field order says nothing."""
    executable = ffprobe or shutil.which("ffprobe")
    if not executable:
        raise MediaError("ffprobe was not found; install FFmpeg or set its path in Settings")
    probe = _ffprobe(executable, ["-show_format", "-show_streams", "-i", str(path)])
    stream = _primary(probe.streams)
    if stream is not None and _scan(stream, []) is None:
        sample = ["-select_streams", str(stream.index), "-read_intervals"]
        sample += [f"%+#{FRAME_SAMPLE_PACKETS}", "-show_entries", "frame=interlaced_frame"]
        try:
            probe.frames = _ffprobe(executable, [*sample, "-i", str(path)]).frames
        except MediaError:
            probe.frames = []
    return technical(probe, path)
