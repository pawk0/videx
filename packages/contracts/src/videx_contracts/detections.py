"""Detected issues: defects the collector finds in a file's bytes (docs/DESIGN.md "Detected
issues", docs/API.md section 1).

Codes form a fixed list shared by the collector, which reports them, and the server, which
stores them; both come from this package, so they change together. ``describe`` turns a code
and its details into the sentence the catalog and the collector show.

The collector's checks fall in two groups, each with its own version: the probe checks, found
with the media inspection, which any collection can run again cheaply, and the read checks,
which need the whole file read. Each code belongs to one group (``CODE_GROUPS``). A set says
which version of each group ran and whether every check of it did, and the server replaces each
group's part of a stored set on its own (``replaces``).
"""

from collections.abc import Iterable
from typing import Annotated, Literal, Protocol

from pydantic import Field, model_validator

from videx_contracts.common import INT64_MAX, Contract, PositiveInt

type CheckGroup = Literal["probe", "read"]

CHECK_GROUPS: tuple[CheckGroup, ...] = ("probe", "read")

# The version of each group of the collector's checks (``videx_collector.detection.probe`` and
# ``videx_collector.detection.read``), raised whenever a change to that group, or to what its
# checks read, can give a different result for the same bytes. Raising the read version makes
# the collector read known files in full again; raising the probe version only inspects them
# again. They live here so the server knows them too, and can tell files checked by an older
# collector. Both continue the single version the checks had before the split (7). Read version 8
# added no check: it has known files read once more for ``TechnicalMetadata.video_stream_bytes``,
# which the packet scan of the read checks measures.
PROBE_CHECKS_VERSION = 9
READ_CHECKS_VERSION = 10
CHECKS_VERSIONS: dict[CheckGroup, int] = {
    "probe": PROBE_CHECKS_VERSION,
    "read": READ_CHECKS_VERSION,
}

type DetectionCode = Literal[
    "unreadable",
    "zero_filled_blocks",
    "truncated",
    "timestamp_gaps",
    "missing_fragments",
    "continuity_breaks",
    "repeated_video",
    "audio_missing",
    "audio_video_length_mismatch",
    "mixed_interlacing",
]

# In display order: likeliest to mean a broken download first.
DETECTION_CODES: tuple[str, ...] = (
    "unreadable",
    "zero_filled_blocks",
    "truncated",
    "timestamp_gaps",
    "missing_fragments",
    "continuity_breaks",
    "repeated_video",
    "audio_missing",
    "audio_video_length_mismatch",
    "mixed_interlacing",
)

DETECTION_LABELS: dict[str, str] = {
    "unreadable": "Unreadable",
    "zero_filled_blocks": "Zero-filled data",
    "truncated": "Cut off",
    "timestamp_gaps": "Gaps in the timeline",
    "missing_fragments": "Missing fragments",
    "continuity_breaks": "Broken MPEG-TS continuity",
    "repeated_video": "Repeated video",
    "audio_missing": "No audio",
    "audio_video_length_mismatch": "Audio and video lengths differ",
    "mixed_interlacing": "Mixed interlacing",
}

# The group of checks that finds each code. Moving a code to the other group raises both
# versions.
CODE_GROUPS: dict[str, CheckGroup] = {
    "unreadable": "probe",
    "zero_filled_blocks": "read",
    "truncated": "probe",
    "timestamp_gaps": "read",
    "missing_fragments": "read",
    "continuity_breaks": "read",
    "repeated_video": "read",
    "audio_missing": "probe",
    "audio_video_length_mismatch": "probe",
    "mixed_interlacing": "probe",
}

_DISPLAY_RANK = {code: rank for rank, code in enumerate(DETECTION_CODES)}

MAX_DETAILS = 16
MAX_DETAIL_TEXT = 200

DetailKey = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9_]{0,63}$")]
DetailValue = (
    bool
    | Annotated[int, Field(strict=True, ge=-INT64_MAX - 1, le=INT64_MAX)]
    | Annotated[str, Field(strict=True, max_length=MAX_DETAIL_TEXT)]
)
type Details = dict[str, bool | int | str]


class DetectionInput(Contract):
    """One detected issue as the collector reports it."""

    code: DetectionCode
    details: dict[DetailKey, DetailValue] = {}

    @model_validator(mode="after")
    def _few_details(self) -> DetectionInput:
        if len(self.details) > MAX_DETAILS:
            raise ValueError(f"details must have at most {MAX_DETAILS} keys")
        return self


class ChecksRun(Contract):
    """Which version of one group of checks ran, and whether every check of it did."""

    version: PositiveInt
    complete: bool


class DetectionSet(Contract):
    """Every issue one collection found, with the groups of checks that ran.

    A group left out (None) did not run, and the set makes no claim about its codes. At least
    one group ran, and every item's code belongs to a group that ran. An empty ``items`` list
    means the checks that ran found nothing."""

    probe: ChecksRun | None = None
    read: ChecksRun | None = None
    items: list[DetectionInput] = []

    def run(self, group: CheckGroup) -> ChecksRun | None:
        """The run of ``group``'s checks, or None when they did not run."""
        return self.probe if group == "probe" else self.read

    @property
    def complete(self) -> bool:
        """Whether both groups ran, every check of them."""
        return all(run is not None and run.complete for run in (self.probe, self.read))

    @model_validator(mode="after")
    def _consistent(self) -> DetectionSet:
        codes = [i.code for i in self.items]
        if codes != sorted(set(codes)):
            raise ValueError("items must be sorted by code, without repeated codes")
        if self.probe is None and self.read is None:
            raise ValueError("at least one group of checks must have run")
        for code in codes:
            if self.run(CODE_GROUPS[code]) is None:
                raise ValueError(f"{code} needs the {CODE_GROUPS[code]} checks, which did not run")
        return self


class Detection(Contract):
    """A stored detected issue, as read back from the catalog."""

    code: DetectionCode
    details: dict[str, bool | int | str]
    dismissed: bool


def replaces(incoming: ChecksRun, stored: ChecksRun | None) -> bool:
    """Whether a group's incoming run replaces its stored one, and with it the group's codes
    (docs/DESIGN.md "Detected issues").

    A group that never ran takes any run. A complete run gives way only to a complete run of a
    newer version; an incomplete run to any complete run, or an incomplete one of a newer
    version. A complete result is never lost to a partial one."""
    if stored is None:
        return True
    if stored.complete:
        return incoming.complete and incoming.version > stored.version
    return incoming.complete or incoming.version > stored.version


# ---------------------------------------------------------------- display


class _Coded(Protocol):
    @property
    def code(self) -> str: ...


def display_order[T: _Coded](detections: Iterable[T]) -> list[T]:
    """Detected issues in ``DETECTION_CODES`` order, likeliest to mean a broken download first,
    for showing them; sets and the API keep them sorted by code."""
    return sorted(detections, key=lambda d: _DISPLAY_RANK.get(d.code, len(_DISPLAY_RANK)))


def _int(details: Details, key: str) -> int | None:
    value = details.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def format_seconds(micros: int) -> str:
    """A duration such as ``1:02:03`` or ``2:03``, for detected-issue sentences."""
    seconds = round(micros / 1_000_000)
    hours, rest = divmod(abs(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    sign = "-" if seconds < 0 else ""
    if hours:
        return f"{sign}{hours}:{minutes:02d}:{secs:02d}"
    return f"{sign}{minutes}:{secs:02d}"


def _gap(micros: int) -> str:
    seconds = abs(micros) / 1_000_000
    if seconds < 60:
        return f"{seconds:.1f} s"
    return format_seconds(abs(micros))


def format_bytes(size: int) -> str:
    """A byte count in binary units, such as ``48 MiB`` or ``1.5 GiB``."""
    value = float(size)
    for unit in ("bytes", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            if unit == "bytes":
                return f"{size} bytes"
            return f"{value:.1f} {unit}".replace(".0 ", " ")
        value /= 1024
    raise AssertionError("unreachable")


def describe(code: str, details: Details) -> str:
    """One sentence for a detected issue; missing details give a shorter sentence."""
    if code == "zero_filled_blocks":
        blocks, offset = _int(details, "blocks"), _int(details, "first_offset")
        if blocks is None or offset is None:
            return "Part of the file is zero bytes: probably an unfinished download."
        return (
            f"{format_bytes(blocks * 1024 * 1024)} of the file is zero bytes, starting at "
            f"{format_bytes(offset)}: probably an unfinished download."
        )
    if code == "unreadable":
        return "FFmpeg cannot read the file: it is damaged or not a video."
    if code == "truncated":
        return _describe_truncated(details)
    if code == "timestamp_gaps":
        return _describe_gaps(details)
    if code == "missing_fragments":
        return _describe_fragments(details)
    if code == "continuity_breaks":
        return _describe_continuity(details)
    if code == "repeated_video":
        return _describe_repeats(details)
    if code == "audio_missing":
        return "The file has no audio track."
    if code == "audio_video_length_mismatch":
        return _describe_mismatch(details)
    if code == "mixed_interlacing":
        interlaced, sampled = _int(details, "interlaced_frames"), _int(details, "sampled_frames")
        if interlaced is None or sampled is None:
            return "Interlaced and progressive frames are mixed."
        return (
            f"Interlaced and progressive frames are mixed: {interlaced} of {sampled} sampled "
            "frames are interlaced."
        )
    return DETECTION_LABELS.get(code, code)


def _describe_mismatch(details: Details) -> str:
    track, tracks = _int(details, "audio_track"), _int(details, "audio_tracks")
    apart = _int(details, "tracks_apart")
    several = track is not None and tracks is not None
    text = _describe_lengths(details, f"Audio track {track} of {tracks}" if several else "Audio")
    if several and apart is not None and apart > 1:
        text += f" {apart} of the {tracks} audio tracks do not end with the video."
    return text


def _describe_lengths(details: Details, track: str) -> str:
    """Where the video and the audio ``track`` (as a sentence starts with it) end."""
    the_audio = "the audio" if track == "Audio" else f"a{track[1:]}"
    video, audio = _int(details, "video_ends_at_us"), _int(details, "audio_ends_at_us")
    before = _int(details, "audio_ends_before_us")
    video_before = _int(details, "video_ends_before_us")
    if audio is not None and video is None and video_before is not None:
        return (
            f"Video ends before {format_seconds(video_before)}, more than "
            f"{_gap(audio - video_before)} before {the_audio}, which ends at "
            f"{format_seconds(audio)}."
        )
    if video is not None and audio is None and before == 0:
        return f"Nothing of {the_audio} could be read; the video ends at {format_seconds(video)}."
    if video is not None and audio is None and before is not None:
        return (
            f"{track} ends before {format_seconds(before)}, more than "
            f"{_gap(video - before)} before the video, which ends at {format_seconds(video)}."
        )
    if video is None or audio is None:
        return "Audio and video end at different times."
    # A track that ends early is named once, at the start.
    which, other = (track, "audio") if audio < video else ("Video", f"a{track[1:]}")
    return (
        f"{which} ends {_gap(video - audio)} early: {other} ends at {format_seconds(audio)}, "
        f"video at {format_seconds(video)}."
    )


def _describe_truncated(details: Details) -> str:
    declared, ends = _int(details, "declared_us"), _int(details, "ends_at_us")
    before, missing = _int(details, "ends_before_us"), _int(details, "missing_bytes")
    video = "The video ends before the length the file declares"
    if declared is not None and ends is not None:
        video = (
            f"The video ends at {format_seconds(ends)}, {_gap(declared - ends)} before the "
            f"{format_seconds(declared)} the file declares"
        )
    elif declared is not None and before == 0:
        video = f"Nothing of the {format_seconds(declared)} the file declares could be read"
    elif declared is not None and before is not None:
        video = (
            f"The video ends before {format_seconds(before)}, more than "
            f"{_gap(declared - before)} before the {format_seconds(declared)} the file declares"
        )
    if missing is None:
        return f"{video}: it may be cut off."
    cut = f"The file is cut off: the last {format_bytes(missing)} it declares are missing."
    return cut if declared is None else f"{cut} {video}."


def _describe_gaps(details: Details) -> str:
    gaps, first = _int(details, "gaps"), _int(details, "first_at_us")
    longest = _int(details, "longest_us")
    if gaps is None or first is None or longest is None or gaps < 1:
        text = "The timestamps jump forward: parts of the download may be missing."
    elif gaps == 1:
        text = (
            f"The timestamps jump {_gap(longest)} at {format_seconds(first)}: part of the "
            "download may be missing."
        )
    else:
        text = (
            f"The timestamps jump forward {gaps} times, first at {format_seconds(first)}, by "
            f"up to {_gap(longest)}: parts of the download may be missing."
        )
    if details.get("in_all_streams") is False:
        text += " Not every track jumps, so it may be a dropout at the source."
    backward = _int(details, "backward_jumps")
    if backward:
        text += (
            " The timestamps also jump backwards, as at a spliced-in ad, so the jumps may be "
            "splices rather than lost segments."
        )
    return text


def _describe_fragments(details: Details) -> str:
    missing, holes = _int(details, "missing"), _int(details, "holes")
    offset = _int(details, "first_offset")
    if missing is None or holes is None or offset is None or missing < 1 or holes < 1:
        return "The fragment numbers skip: parts of the download may be missing."
    fragments = "One fragment is" if missing == 1 else f"{missing} fragments are"
    if holes == 1:
        return (
            f"{fragments} missing from the numbering, {format_bytes(offset)} into the file: part "
            "of the download may be missing."
        )
    return (
        f"{fragments} missing from the numbering in {holes} places, the first "
        f"{format_bytes(offset)} into the file: parts of the download may be missing."
    )


def _describe_continuity(details: Details) -> str:
    breaks, first = _int(details, "breaks"), _int(details, "first_at_us")
    if breaks is None or breaks < 1:
        return "The MPEG-TS continuity counters break: parts of the download may be missing."
    if breaks == 1:
        where = "" if first is None else f" at {format_seconds(first)}"
        return f"The MPEG-TS continuity counters break{where}: part of the download may be missing."
    where = "" if first is None else f", first at {format_seconds(first)}"
    return (
        f"The MPEG-TS continuity counters break {breaks} times{where}: parts of the download may "
        "be missing."
    )


def _describe_repeats(details: Details) -> str:
    repeats, first = _int(details, "repeats"), _int(details, "first_at_us")
    longest = _int(details, "longest_us")
    if repeats is None or first is None or longest is None or repeats < 1:
        return "Parts of the video are in the file twice in a row: the download may be damaged."
    if repeats == 1:
        return (
            f"{_gap(longest)} of video at {format_seconds(first)} is in the file twice in a row: "
            "part of the download may have been written twice."
        )
    return (
        f"{repeats} pieces of video are in the file twice in a row, the first at "
        f"{format_seconds(first)}, up to {_gap(longest)} long: parts of the download may have "
        "been written twice."
    )
