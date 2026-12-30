"""Find where two copies of a video line up, when one of them has more in front, such as an intro
(docs/DESIGN.md "Comparing local copies").

FFmpeg decodes the start of both files into *tracks*: a few numbers every ``TICK_S``. For sound
they are the loudness of a few frequency bands, for pictures the brightness of a few cells. Each
number is compared with its neighbour, and that difference with the one ``SPAN`` ticks earlier;
only the sign is kept, one bit. Neither another encoder, resolution, volume, nor brightness
changes much of it, and what stands still leaves only noise.

Every offset is then tried: at the right one, piece after piece of the two tracks has mostly the
same bits. Sound is tried first, since it decodes a hundred times faster than pictures; pictures
stand in for files without it. Reading either means reading all of that part of the file, which
takes a hard disk several seconds for a few minutes of video. So a short part is tried first, and
is enough when the offset found accounts for the whole difference in length. Last, a few seconds
of pictures around the place found give the offset to the frame, as sound can be some frames off
the picture and says nothing about frames.
"""

import math
import shutil
import subprocess
import time
from array import array
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
from typing import cast

from videx_collector.inspection.ffprobe import InspectionError, run_ffprobe

type Cancelled = Callable[[], bool]

# How much of the start of each file is searched, in seconds: more only when less does not settle
# it. Each search starts over, but what it reads again is still in the system's cache.
SOUND_SEARCHES_S = (30, 90, 300)
PICTURE_SEARCHES_S = (60, 180)  # Fewer, as pictures take far longer to decode.
# How far the offset may be from the difference in length to account for it. Sound and picture
# seldom end together.
LENGTH_SLACK_S = 1.0
# Files without sound this close in length are taken to line up, as only decoding pictures could
# tell. With sound it is no proof: two excerpts of the same length can start at different places.
SAME_LENGTH_S = 0.1
TICK_S = 0.05
SPAN = 8  # Ticks: how long each number is averaged over, and how far back it is compared.
PIECE = 80  # Ticks: the tracks are compared in pieces of this length (4 s).
MIN_PIECES = 2  # Pieces that must match, two more than at any other offset.
MAX_WRONG = 0.3  # Share of differing bits in a matching piece; unrelated ones differ in half.
MIN_KNOWN = 0.5  # Share of a piece's bits that must be known: there is no change in silence.
NEAR = 20  # Ticks: offsets this close to the best one are the same finding, not a rival.

SAMPLE_RATE = 4000
BAND_EDGES = (200, 350, 500, 700, 950, 1250, 1600)  # Hz, between the bands.
CELLS = (9, 6)

# The fine search, in pictures around a matching piece.
FINE_RATE = 200  # Frames per second, the last frame repeated: offsets are found to 5 ms.
FINE_CELLS = (17, 9)
FINE_LENGTH_S = 6.0
FINE_REACH_S = 0.7  # How far around the offset found it is looked for.
FINE_SPAN = 40  # Frames (0.2 s): how far back a cell's brightness is compared.
FINE_MAX_WRONG = 0.4  # High, as a crop or bars move every cell; the rise is what tells.
FINE_RISE = 0.015  # How much worse offsets 0.2 s to either side must be, or nothing moves there.
UNSURE_S = 0.1  # Offsets below this need pictures: encoders delay sound by as much.

# Seeking in MPEG-TS lands on the keyframe after the place asked for, so ask for one before it.
MPEGTS_EARLIER_S = 10.0

PROCESS_TIMEOUT_S = 90.0
POLL_S = 0.2


class AligningError(Exception):
    """The files could not be read for comparing them."""


class AligningCancelled(Exception):
    """The user did not want to wait."""


@dataclass(frozen=True, slots=True)
class Track:
    """One number per bit position and tick, reduced to its sign, in two integers: the bits, and
    which of them are known. Tick 0 is in the lowest bits."""

    bits: int
    known: int
    width: int  # Bits per tick.
    ticks: int


@dataclass(frozen=True, slots=True)
class Match:
    offset: int  # Ticks: where the right file shows what the left one shows at 0.
    pieces: tuple[int, ...]  # Where the matching pieces start, in ticks of the left file.


@dataclass(frozen=True, slots=True)
class Source:
    path: Path
    duration: float | None
    has_sound: bool
    is_mpegts: bool
    # When the file and its video stream start, by the timestamps in it. Every time here counts
    # from the start of the video, as the viewer's do.
    start: float
    video_start: float


def find_ffmpeg(ffprobe: str) -> str | None:
    """The ffmpeg installed beside ``ffprobe``, otherwise the one on PATH."""
    located = shutil.which(ffprobe)
    if located is not None:
        probe = Path(located)
        beside = probe.with_name("ffmpeg" + probe.suffix)
        if beside.is_file():
            return str(beside)
    return shutil.which("ffmpeg")


def find_offset(
    ffprobe: str, ffmpeg: str, left: Path, right: Path, cancelled: Cancelled
) -> float | None:
    """How many seconds later ``right`` shows what ``left`` shows, negative when it is earlier:
    0 when they already line up, None when they have nothing in common that could be found."""
    a, b = _source(ffprobe, left), _source(ffprobe, right)
    longer = None
    if a.duration is not None and b.duration is not None:
        longer = b.duration - a.duration
    decoder = Decoder(ffmpeg, cancelled)
    by_sound = a.has_sound and b.has_sound
    if not by_sound and longer is not None and abs(longer) < SAME_LENGTH_S:
        return 0.0
    found = _search(decoder, a, b, by_sound, longer)
    if found is None:
        return None
    offset = found.offset * TICK_S
    sound_agrees = by_sound and abs(offset) < UNSURE_S
    if sound_agrees and longer is not None and abs(longer) < LENGTH_SLACK_S:
        return 0.0  # At most a frame or two off, not worth decoding pictures for.
    fine = _refine(decoder, a, b, found)
    if fine is None:
        return 0.0 if sound_agrees else offset
    return fine


def _search(
    decoder: Decoder, left: Source, right: Source, by_sound: bool, longer: float | None
) -> Match | None:
    """The best match in the start of both files, reading no more of them than needed.

    A match in a short part can be misleading, as when both start with the same opening and one
    goes on with something extra. Then ``longer``, how much longer the right file is, does not
    agree with it."""
    read = decoder.sound if by_sound else decoder.pictures
    found = None
    for length in SOUND_SEARCHES_S if by_sound else PICTURE_SEARCHES_S:
        found = match(read(left, length), read(right, length))
        if (
            found is not None
            and longer is not None
            and abs(found.offset * TICK_S - longer) < LENGTH_SLACK_S
        ):
            break
    return found


# ---------------------------------------------------------------- reading the files


def _number(value: object) -> float | None:
    if not isinstance(value, str | int | float):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _source(ffprobe: str, path: Path) -> Source:
    entries = (
        "format=format_name,duration,start_time:stream=codec_type,start_time:stream_disposition"
    )
    try:
        report = run_ffprobe(ffprobe, ["-show_entries", entries, str(path)], timeout=30)
    except InspectionError as exc:
        raise AligningError(str(exc)) from exc
    return parse_source(path, report)


def parse_source(path: Path, report: object) -> Source:
    data = cast(dict[str, object], report) if isinstance(report, dict) else {}
    container = data.get("format")
    streams = data.get("streams")
    form = cast(dict[str, object], container) if isinstance(container, dict) else {}
    listed = cast(list[object], streams) if isinstance(streams, list) else []
    known = [cast(dict[str, object], s) for s in listed if isinstance(s, dict)]
    video = next((s for s in known if s.get("codec_type") == "video" and not _is_cover(s)), None)
    if video is None:
        raise AligningError(f"{path.name} has no video")
    start = _number(form.get("start_time")) or 0.0
    video_start = _number(video.get("start_time"))
    has_sound = any(s.get("codec_type") == "audio" for s in known)
    is_mpegts = form.get("format_name") == "mpegts"
    return Source(
        path,
        _number(form.get("duration")),
        has_sound,
        is_mpegts,
        start,
        start if video_start is None else video_start,
    )


def _is_cover(stream: dict[str, object]) -> bool:
    disposition = stream.get("disposition")
    return isinstance(disposition, dict) and bool(
        cast(dict[str, object], disposition).get("attached_pic")
    )


class Decoder:
    """Decodes parts of files into tracks. ``AligningError`` when ffmpeg fails or takes too long,
    ``AligningCancelled`` once ``cancelled`` says so."""

    def __init__(self, ffmpeg: str, cancelled: Cancelled) -> None:
        self.ffmpeg = ffmpeg
        self.cancelled = cancelled

    def _run(self, arguments: Sequence[str]) -> bytes:
        # -copyts: otherwise ffmpeg moves the timestamps, for some formats by the start of the
        # streams it reads rather than of the file.
        argv = [self.ffmpeg, "-v", "error", "-nostdin", "-copyts", *arguments, "pipe:1"]
        deadline = time.monotonic() + PROCESS_TIMEOUT_S
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise AligningError(f"ffmpeg could not run: {exc}") from exc
        with process:
            while True:
                try:
                    data, _ = process.communicate(timeout=POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    if self.cancelled():
                        process.kill()
                        raise AligningCancelled from None
                    if time.monotonic() > deadline:
                        process.kill()
                        raise AligningError("reading the files took too long") from None
        if self.cancelled():
            raise AligningCancelled
        # A file that is damaged further on still gives what came before.
        if process.returncode != 0 and not data:
            raise AligningError("ffmpeg could not read the files")
        return data

    def sound(self, source: Source, length: float) -> Track:
        bands = len(BAND_EDGES) + 1
        labels = "".join(f"[b{i}]" for i in range(bands))
        filters = (
            f"[0:a:0]asetpts=PTS-({source.video_start})/TB,"
            f"aresample={SAMPLE_RATE}:async=1:first_pts=0,aformat=channel_layouts=mono,"
            f"acrossover=split={' '.join(map(str, BAND_EDGES))}{labels};"
            f"{labels}amerge=inputs={bands}[out]"
        )
        reading = ["-t", str(length), "-vn", "-sn", "-dn", "-i", str(source.path)]
        output = ["-filter_complex", filters, "-map", "[out]", "-f", "s16le"]
        data = self._run([*reading, *output])
        samples = array("h")
        samples.frombytes(data[: len(data) - len(data) % (2 * bands)])
        step = round(SAMPLE_RATE * TICK_S)
        loudness: list[list[int]] = []
        for band in range(bands):
            channel = samples[band::bands]
            chunks = (channel[i : i + step] for i in range(0, len(channel) - step + 1, step))
            loudness.append([int(math.sumprod(chunk, chunk)) for chunk in chunks])
        # Loudness is judged by ratio, so quiet and loud bands count the same.
        levels = [[math.log(1 + e) if e else None for e in _average(band)] for band in loudness]
        return track(zip(*levels, strict=True))

    def pictures(self, source: Source, length: float) -> Track:
        frames = self._frames(source, 0, length, round(1 / TICK_S), CELLS)
        cells = [_average([frame[i] for frame in frames]) for i in range(CELLS[0] * CELLS[1])]
        return track(zip(*cells, strict=True), CELLS[0])

    def fine_pictures(self, source: Source, start: float, length: float) -> list[bytes]:
        return self._frames(source, start, length, FINE_RATE, FINE_CELLS)

    def _frames(
        self, source: Source, start: float, length: float, rate: int, size: tuple[int, int]
    ) -> list[bytes]:
        """Tiny grey pictures at a fixed rate, whatever the frame rate of the file."""
        width, height = size
        earlier = min(start, MPEGTS_EARLIER_S) if source.is_mpegts else 0.0
        begin = start - earlier
        filters = (
            f"setpts=PTS-({source.video_start + begin})/TB,"
            f"scale={width}:{height}:flags=area,format=gray,fps={rate}:start_time=0"
        )
        seek = max(0.0, begin + source.video_start - source.start)
        reading = ["-ss", f"{seek:.3f}", "-t", f"{length + earlier:.3f}", "-an", "-sn", "-dn"]
        output = ["-map", "0:V:0", "-vf", filters, "-f", "rawvideo"]
        data = self._run([*reading, "-i", str(source.path), *output])
        step = width * height
        first, count = round(earlier * rate), round(length * rate)
        frames = [data[i : i + step] for i in range(0, len(data) - step + 1, step)]
        return frames[first : first + count]


# ---------------------------------------------------------------- tracks


def _average(values: Sequence[int]) -> list[int]:
    """The sum of each ``SPAN`` neighbouring values."""
    sums = [0, *accumulate(values)]
    return [after - before for before, after in zip(sums, sums[SPAN:], strict=False)]


def track(rows: Iterable[Sequence[float | None]], row_width: int | None = None) -> Track:
    """The signs of how much the difference between neighbouring numbers changed over ``SPAN``
    ticks. ``rows`` has a row of numbers per tick; with ``row_width``, each is a picture of rows
    that long, and the end of one is no neighbour of the start of the next. No change at all, as
    in digital silence or a black screen, is unknown."""
    listed = list(rows)
    size = len(listed[0]) if listed else 0
    pairs = [i for i in range(size - 1) if row_width is None or (i + 1) % row_width]
    count = (len(pairs) + 7) // 8  # Whole bytes per tick, so that pieces are slices of bytes.
    bits, known = bytearray(), bytearray()
    for before, now in zip(listed, listed[SPAN:], strict=False):
        tick_bits = tick_known = 0
        for bit, i in enumerate(pairs):
            a, b, c, d = now[i], now[i + 1], before[i], before[i + 1]
            if a is None or b is None or c is None or d is None:
                continue
            change = (a - b) - (c - d)
            if change:
                tick_known |= 1 << bit
                if change > 0:
                    tick_bits |= 1 << bit
        bits += tick_bits.to_bytes(count, "little")
        known += tick_known.to_bytes(count, "little")
    return Track(
        int.from_bytes(bits, "little"),
        int.from_bytes(known, "little"),
        len(pairs),
        max(0, len(listed) - SPAN),
    )


def match(left: Track, right: Track) -> Match | None:
    """The offset at which the most pieces of ``left`` are in ``right``; None when too few are,
    or when another offset is about as good, as with a loop or a steady tone."""
    stride = (left.width + 7) // 8
    piece = PIECE * stride
    enough = MIN_KNOWN * PIECE * left.width
    found: list[tuple[float, int, tuple[int, ...]]] = []
    for offset in range(PIECE - left.ticks, right.ticks - PIECE + 1):
        shift = offset * stride * 8
        bits = right.bits >> shift if shift >= 0 else right.bits << -shift
        both = left.known & (right.known >> shift if shift >= 0 else right.known << -shift)
        length = left.ticks * stride
        both_bytes = both.to_bytes(length, "little")
        wrong_bytes = ((left.bits ^ bits) & both).to_bytes(length, "little")
        first = max(0, -offset)
        last = min(left.ticks, right.ticks - offset) - PIECE
        score, pieces = 0.0, list[int]()
        for start in range(-(-first // PIECE) * PIECE, last + 1, PIECE):
            part = slice(start * stride, start * stride + piece)
            total = int.from_bytes(both_bytes[part]).bit_count()
            if total < enough:
                continue
            wrong = int.from_bytes(wrong_bytes[part]).bit_count() / total
            if wrong < MAX_WRONG:
                score += MAX_WRONG - wrong
                pieces.append(start)
        if pieces:
            found.append((score, offset, tuple(pieces)))
    if not found:
        return None
    _, offset, pieces = max(found)
    rival = max((len(p) for _, o, p in found if abs(o - offset) > NEAR), default=0)
    if len(pieces) < rival + MIN_PIECES:
        return None
    return Match(offset, pieces)


# ---------------------------------------------------------------- to the frame


def _refine(decoder: Decoder, left: Source, right: Source, found: Match) -> float | None:
    """The offset in seconds from pictures around the matching pieces, None when they do not
    settle it: nothing moves there, or the pictures differ."""
    # Spread over what matches, starting in the middle.
    places = [found.pieces[len(found.pieces) * quarter // 4] for quarter in (2, 1, 3)]
    for place in dict.fromkeys(places):
        start = place * TICK_S
        begin = max(0.0, start + found.offset * TICK_S - FINE_REACH_S)
        a = decoder.fine_pictures(left, start, FINE_LENGTH_S)
        b = decoder.fine_pictures(right, begin, FINE_LENGTH_S + 2 * FINE_REACH_S)
        moved = fine_offset(a, b)
        if moved is not None:
            return begin + moved / FINE_RATE - start
    return None


def _shapes(frames: Sequence[bytes]) -> list[bytes]:
    """Per picture from ``FINE_SPAN`` on, one bit for each cell that is brighter than the one to
    its right, and one for each that is brighter than it was ``FINE_SPAN`` pictures before."""
    size = FINE_CELLS[0] * FINE_CELLS[1]
    shapes: list[bytes] = []
    last: tuple[bytes, bytes] | None = None
    shape = b""
    for before, now in zip(frames, frames[FINE_SPAN:], strict=False):
        if (before, now) != last:  # Most are repeated, to fill the rate.
            last = (before, now)
            outline = sum(1 << i for i in range(size - 1) if now[i] > now[i + 1])
            change = sum(1 << i for i in range(size) if now[i] > before[i])
            shape = (outline | change << size).to_bytes((2 * size + 7) // 8)
        shapes.append(shape)
    return shapes


def fine_offset(a: Sequence[bytes], b: Sequence[bytes]) -> int | None:
    """Where in ``b`` the pictures ``a`` start, in frames; None when no place is clearly best."""
    needle, hay = _shapes(a), _shapes(b)
    places = len(hay) - len(needle) + 1
    if not needle or places < 1:
        return None
    stride = len(needle[0])
    hay_bytes, length = b"".join(hay), len(needle) * stride
    whole = int.from_bytes(b"".join(needle))
    bits = len(needle) * 2 * FINE_CELLS[0] * FINE_CELLS[1]
    wrong = [
        (whole ^ int.from_bytes(hay_bytes[i * stride : i * stride + length])).bit_count() / bits
        for i in range(places)
    ]
    least = min(wrong)
    best = wrong.index(least)
    if least > FINE_MAX_WRONG or best < FINE_SPAN or best + FINE_SPAN >= places:
        return None
    if min(wrong[best - FINE_SPAN], wrong[best + FINE_SPAN]) - least < FINE_RISE:
        return None
    return best
