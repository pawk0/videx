"""Browser catalog listings: sortable, numbered pages with totals, and attention counts.

The JSON API keeps its stable keyset cursors (docs/API.md section 4); these offset pages are
for people browsing the catalog, where jumping back and seeing totals matter more than
stability under concurrent edits.
"""

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Float,
    Select,
    SQLColumnExpression,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    null,
    or_,
    select,
)
from sqlalchemy.orm import Session, aliased

from videx_contracts.api import resources as r
from videx_contracts.common import ACCEPTED_ASSESSMENTS, ASSESSMENTS
from videx_contracts.detections import PROBE_CHECKS_VERSION, READ_CHECKS_VERSION
from videx_server.db.models import (
    File,
    FileDetectionSet,
    FileFilename,
    FileOrigin,
    FileOriginFilename,
    FileVideoStream,
    Origin,
    OriginWarning,
    Video,
)
from videx_server.errors import not_found
from videx_server.services import queries as q
from videx_server.services import serialize as s
from videx_server.services.matching import DURATION_TOLERANCE_SHARE, DURATION_TOLERANCE_US
from videx_server.services.reads import filter_files, filter_videos

PER_PAGE_CHOICES = (25, 50, 100, 200)
DEFAULT_PER_PAGE = 50

# The name a file is listed under: the first of its encountered names.
_FIRST_FILENAME = func.lower(
    select(func.min(FileFilename.filename))
    .where(FileFilename.file_id == File.id)
    .correlate(File)
    .scalar_subquery()
)
# The file list and the files table of a video's page.
FILE_SORTS: dict[str, SQLColumnExpression[Any]] = {
    "id": File.id,
    "filename": _FIRST_FILENAME,
    "video": File.video_id,
    "assessment": File.assessment,
    "resolution": File.width * File.height,
    "bitrate": File.bitrate_bps,
    "codec": File.video_codec,
    "duration": File.duration_us,
    "size": File.byte_size,
}
_VIDEO_FILE_COUNT = (
    select(func.count(File.id)).where(File.video_id == Video.id).correlate(Video).scalar_subquery()
)

# Files waiting to be identified: saved without a video and not rejected. A file rejected
# without being identified needs no video, so it never waits in the unidentified list or queue.
UNIDENTIFIED = and_(File.video_id.is_(None), File.assessment != "rejected")

# The file list's ``video`` filter, besides a video number: files assigned to any video, or
# unidentified ones.
ASSIGNED = "assigned"
UNIDENTIFIED_FILTER = "unidentified"

# The ``issue`` filter's values for files with any detected issue they have not dismissed, and
# for files with none; any other value is a detection code.
ANY_ISSUE = "any"
NO_ISSUE = "none"


def _issue_filters(issue: str | None) -> dict[str, Any]:
    """``filter_files`` arguments for an ``issue`` filter value."""
    if issue in (ANY_ISSUE, NO_ISSUE):
        return {"detected": issue == ANY_ISSUE}
    return {"detection": issue}


# How far apart a video's files are, to take the easy decisions first: its best file (most
# pixels, then highest bitrate) against its worst (fewest, then lowest), among the kept,
# needs-upgrade and unreviewed files whose resolution and bitrate are known. The gap is the
# larger of the pixel ratio and the bitrate ratio. Bitrates are compared only between files of
# the same known codec; otherwise only the pixels count. There is a gap only where the best
# file is ahead: a best file with a lower bitrate of the same codec is a trade-off, not an
# easy call.
_CONSIDERED = (*ACCEPTED_ASSESSMENTS, "unreviewed")
_Best, _Worst = aliased(File), aliased(File)


def _extreme_file(*ordering: Any) -> Any:
    """The first of the enclosing query's video's comparable files in ``ordering``."""
    return (
        select(File.id)
        .where(
            File.video_id == Video.id,
            File.assessment.in_(_CONSIDERED),
            File.width.is_not(None),
            File.bitrate_bps.is_not(None),
        )
        .order_by(*ordering, File.id)
        .limit(1)
        .correlate(Video)
        .scalar_subquery()
    )


_PIXELS = File.width * File.height
_BEST_FILE = _extreme_file(_PIXELS.desc(), File.bitrate_bps.desc())
_WORST_FILE = _extreme_file(_PIXELS.asc(), File.bitrate_bps.asc())
_PIXEL_RATIO = cast(_Best.width * _Best.height, Float) / (_Worst.width * _Worst.height)
_BITRATE_RATIO = case(
    (_Best.video_codec == _Worst.video_codec, cast(_Best.bitrate_bps, Float) / _Worst.bitrate_bps)
)
_BITRATE_GAP = func.coalesce(_BITRATE_RATIO, 1.0)
_GAP = case((_PIXEL_RATIO >= _BITRATE_GAP, _PIXEL_RATIO), else_=_BITRATE_GAP)
_HAS_GAP = (or_(_BITRATE_RATIO.is_(None), _BITRATE_RATIO >= 1), _GAP > 1)
GAP_SCORE = (
    select(_GAP)
    .select_from(_Best)
    .join(_Worst, _Worst.id == _WORST_FILE)
    .where(_Best.id == _BEST_FILE, *_HAS_GAP)
    .correlate(Video)
    .scalar_subquery()
)


def best_first(pixels: int | None, bitrate: int | None, file_id: int) -> tuple[object, ...]:
    """A sort key putting files in the order the easy-call score picks its best and worst
    file from: most pixels, then highest bitrate, then lowest id. An unknown value sorts after
    every known one, so the order agrees with the score's on every file the score considers."""
    return (pixels is None, -(pixels or 0), bitrate is None, -(bitrate or 0), file_id)


@dataclass(frozen=True, slots=True)
class FileGap:
    """A video's best file against its worst; ``bitrate`` is ``None`` when not compared."""

    best_id: int
    worst_id: int
    pixels: float
    bitrate: float | None
    score: float


# What is left to decide on a video: how many unreviewed files it has, and how many bytes they
# take up (the known sizes only; ``None`` when none is known).
_UNREVIEWED_COUNT = (
    select(func.count(File.id))
    .where(File.video_id == Video.id, File.assessment == "unreviewed")
    .correlate(Video)
    .scalar_subquery()
)
_UNREVIEWED_SIZE = (
    select(func.sum(File.byte_size))
    .where(File.video_id == Video.id, File.assessment == "unreviewed")
    .correlate(Video)
    .scalar_subquery()
)

# How many of a video's unreviewed files have the same video stream as another of its files that
# is accepted or unreviewed, so their picture need not be judged; null when none has. This is
# ``matching.VideoStream.same_encode`` in SQL, over the files the Compare panel shows.
_Mine, _Other = aliased(File), aliased(File)
_MyStream, _OtherStream = aliased(FileVideoStream), aliased(FileVideoStream)
_duration_difference = func.abs(_Mine.duration_us - _Other.duration_us)
_SAME_STREAM = (
    exists()
    .where(
        _Other.video_id == _Mine.video_id,
        _Other.id != _Mine.id,
        _Other.assessment.in_(_CONSIDERED),
        _OtherStream.file_id == _Other.id,
        _OtherStream.byte_size == _MyStream.byte_size,
        # An unknown codec or duration on either side does not rule a match out.
        or_(
            func.coalesce(_Mine.video_codec, "") == "",
            func.coalesce(_Other.video_codec, "") == "",
            func.lower(_Mine.video_codec) == func.lower(_Other.video_codec),
        ),
        or_(
            _duration_difference.is_(None),
            _duration_difference <= DURATION_TOLERANCE_US,
            _duration_difference <= DURATION_TOLERANCE_SHARE * _Mine.duration_us,
            _duration_difference <= DURATION_TOLERANCE_SHARE * _Other.duration_us,
        ),
    )
    .correlate(_Mine, _MyStream)
)
SAME_STREAM_COUNT = (
    select(func.nullif(func.count(_Mine.id), 0))
    .select_from(_Mine)
    .join(_MyStream, _MyStream.file_id == _Mine.id)
    .where(_Mine.video_id == Video.id, _Mine.assessment == "unreviewed", _SAME_STREAM)
    .correlate(Video)
    .scalar_subquery()
)

VIDEO_SORTS: dict[str, SQLColumnExpression[Any]] = {
    "id": Video.id,
    "name": func.lower(Video.name),
    "clip": Video.clip_classification,
    "source": Video.source_video_id,
    "files": _VIDEO_FILE_COUNT,
    "gap": GAP_SCORE,
    "unreviewed": _UNREVIEWED_COUNT,
    "unreviewed_size": _UNREVIEWED_SIZE,
    "same_stream": SAME_STREAM_COUNT,
}


def _has_file(*conditions: Any) -> Any:
    """Whether the video in the enclosing query has a file matching ``conditions``."""
    return exists().where(File.video_id == Video.id, *conditions)


# A video with an unreviewed file beside an accepted one, or with several unreviewed files and
# none accepted yet: a decision to make.
_TO_COMPARE = and_(
    _has_file(File.assessment == "unreviewed"),
    or_(_has_file(File.assessment.in_(ACCEPTED_ASSESSMENTS)), _UNREVIEWED_COUNT > 1),
)
# Filters on a video's files, for the video list, with their labels.
VIDEO_FILE_FILTERS: dict[str, str] = {
    "none": "Without files",
    "any": "With files",
    "no_accepted": "Has files, none accepted",
    "needs_upgrade": "Has a file needing upgrade",
    "unreviewed": "Has an unreviewed file",
    "to_compare": "Has files to compare",
}

# The video list's clip filter, with its labels: a clip classification, or clips whose source
# video is not recorded.
WITHOUT_SOURCE = "without_source"
CLIP_FILTERS: dict[str, str] = {
    "clip": "Yes",
    WITHOUT_SOURCE: "Yes, without a known source",
    "not_clip": "No",
    "unknown": "Unknown",
}


def _filter_clip[*Ts](stmt: Select[*Ts], text: str | None, clip: str | None) -> Select[*Ts]:
    """The video list's search and clip filter."""
    if clip == WITHOUT_SOURCE:
        return filter_videos(stmt, text, None, source_missing=True)
    return filter_videos(stmt, text, clip, None)


_ORIGIN_FILE_COUNT = (
    select(func.count(FileOrigin.file_id))
    .where(FileOrigin.origin_id == Origin.id)
    .correlate(Origin)
    .scalar_subquery()
)
_ORIGIN_LAST_ADDED = (
    select(func.max(FileOrigin.added_at))
    .where(FileOrigin.origin_id == Origin.id)
    .correlate(Origin)
    .scalar_subquery()
)
# The first label shown for an origin: the one of its earliest file that has one.
_ORIGIN_FIRST_LABEL = func.lower(
    select(FileOrigin.label)
    .where(FileOrigin.origin_id == Origin.id, FileOrigin.label != "")
    .order_by(FileOrigin.added_at, FileOrigin.file_id)
    .limit(1)
    .correlate(Origin)
    .scalar_subquery()
)
ORIGIN_SORTS: dict[str, SQLColumnExpression[Any]] = {
    "id": Origin.id,
    "kind": Origin.kind,
    "value": func.lower(Origin.value),
    "labels": _ORIGIN_FIRST_LABEL,
    "files": _ORIGIN_FILE_COUNT,
    "added": _ORIGIN_LAST_ADDED,
}

# The files on an origin's page. A column listing several names sorts by the first.
ORIGIN_FILE_SORTS: dict[str, SQLColumnExpression[Any]] = {
    "file": File.id,
    "filename": _FIRST_FILENAME,
    "video": File.video_id,
    "assessment": File.assessment,
    "label": func.lower(FileOrigin.label),
    "names": func.lower(
        select(func.min(FileOriginFilename.filename))
        .where(
            FileOriginFilename.file_id == FileOrigin.file_id,
            FileOriginFilename.origin_id == FileOrigin.origin_id,
        )
        .correlate(FileOrigin)
        .scalar_subquery()
    ),
    "notes": func.lower(FileOrigin.notes),
    "added": FileOrigin.added_at,
}


@dataclass(frozen=True, slots=True)
class Listing:
    """What to show: a sort column, its direction, and a 1-based page number."""

    sort: str = "id"
    descending: bool = False
    page: int = 1
    per_page: int = DEFAULT_PER_PAGE

    @classmethod
    def parse(
        cls,
        sorts: dict[str, SQLColumnExpression[Any]],
        sort: str | None,
        direction: str | None,
        page: str | None,
        per_page: str | None,
    ) -> Listing:
        """Lenient parsing of query parameters: anything unknown falls back to the default."""
        try:
            number = max(1, int(page or "1"))
        except ValueError:
            number = 1
        try:
            size = int(per_page or DEFAULT_PER_PAGE)
        except ValueError:
            size = DEFAULT_PER_PAGE
        return cls(
            sort=sort if sort in sorts else "id",
            descending=direction == "desc",
            page=number,
            per_page=size if size in PER_PAGE_CHOICES else DEFAULT_PER_PAGE,
        )


@dataclass(frozen=True, slots=True)
class BrowsePage[T]:
    items: list[T]
    total: int
    page: int
    per_page: int

    @property
    def pages(self) -> int:
        return max(1, math.ceil(self.total / self.per_page))

    @property
    def first_index(self) -> int:
        return 0 if not self.items else (self.page - 1) * self.per_page + 1

    @property
    def last_index(self) -> int:
        return (self.page - 1) * self.per_page + len(self.items)


def _count[*Ts](session: Session, stmt: Select[*Ts]) -> int:
    subquery = stmt.order_by(None).subquery()
    return session.scalar(select(func.count()).select_from(subquery)) or 0


def _ordered[*Ts](
    stmt: Select[*Ts],
    listing: Listing,
    column: SQLColumnExpression[Any],
    tie_breaker: SQLColumnExpression[Any],
) -> Select[*Ts]:
    order = column.desc() if listing.descending else column.asc()
    return stmt.order_by(
        order.nulls_last(), tie_breaker.desc() if listing.descending else tie_breaker
    )


def _browse[M: (File, Video, Origin)](
    session: Session,
    stmt: Select[M],
    listing: Listing,
    column: SQLColumnExpression[Any],
    tie_breaker: SQLColumnExpression[Any],
) -> tuple[list[M], int, int]:
    total = _count(session, stmt)
    pages = max(1, math.ceil(total / listing.per_page))
    page = min(listing.page, pages)  # A stale link past the end shows the last page.
    ordered = _ordered(stmt, listing, column, tie_breaker)
    rows = list(
        session.scalars(ordered.offset((page - 1) * listing.per_page).limit(listing.per_page))
    )
    return rows, total, page


# The file list's ``checks`` filter, with its labels: whether the collector's checks for
# detected issues ran on the file when it was last collected.
CHECKS_FILTERS: dict[str, str] = {
    "not_checked": "Not checked",
    "incomplete": "Some checks didn't run",
    "complete": "All checks ran",
    "older": "Checked by an older collector",
}


def _checks_condition(checks: str) -> Any:
    """Files matching a ``checks`` filter value. Both groups of checks must have run every
    check for a set to be complete; a group that never ran is not older, only incomplete."""
    checked = exists().where(FileDetectionSet.file_id == File.id)
    if checks == "not_checked":
        return ~checked
    if checks == "older":  # Checks changed since did not run; collecting the file runs them.
        return checked.where(
            or_(
                FileDetectionSet.probe_version < PROBE_CHECKS_VERSION,
                FileDetectionSet.read_version < READ_CHECKS_VERSION,
            )
        )
    complete = and_(
        FileDetectionSet.probe_complete.is_(True), FileDetectionSet.read_complete.is_(True)
    )
    return checked.where(complete if checks == "complete" else ~complete)


def checked_by_older(file: r.FileSummary) -> bool:
    """Whether ``file`` matches the ``older`` filter of ``_checks_condition``."""
    probe, read = file.probe_checks, file.read_checks
    return (probe is not None and probe.version < PROBE_CHECKS_VERSION) or (
        read is not None and read.version < READ_CHECKS_VERSION
    )


@dataclass(frozen=True, slots=True)
class FileFilters:
    """The file list's filters, which combine freely.

    ``video`` is a video number, ``ASSIGNED``, ``UNIDENTIFIED_FILTER`` or ``None`` for any.
    Unidentified files leave out rejected ones, which need no video, unless the filter asks for
    rejected files: then it lists the files rejected without being identified.
    """

    text: str | None = None
    video: int | str | None = None
    assessment: str | None = None
    provisional: bool | None = None
    issue: str | None = None
    checks: str | None = None

    def apply[*Ts](self, stmt: Select[*Ts]) -> Select[*Ts]:
        unassigned = None
        if self.video == ASSIGNED:
            unassigned = False
        elif self.video == UNIDENTIFIED_FILTER:
            unassigned = True
        stmt = filter_files(
            stmt,
            text=self.text,
            video_id=self.video if isinstance(self.video, int) else None,
            unassigned=unassigned,
            assessment=self.assessment,
            provisional=self.provisional,
            **_issue_filters(self.issue),
        )
        if self.video == UNIDENTIFIED_FILTER and self.assessment is None:
            stmt = stmt.where(File.assessment != "rejected")
        if self.checks is not None:
            stmt = stmt.where(_checks_condition(self.checks))
        return stmt

    @property
    def queues(self) -> bool:
        """Whether the list holds files waiting to be identified, to go through one by one."""
        return self.video == UNIDENTIFIED_FILTER and self.assessment != "rejected"

    @property
    def hides_rejected(self) -> bool:
        """Whether the list leaves out files rejected without being identified."""
        return self.video == UNIDENTIFIED_FILTER and self.assessment is None


def browse_files(
    session: Session, listing: Listing, filters: FileFilters
) -> BrowsePage[r.FileSummary]:
    stmt = filters.apply(select(File))
    rows, total, page = _browse(session, stmt, listing, FILE_SORTS[listing.sort], File.id)
    return BrowsePage([s.file_summary(f) for f in rows], total, page, listing.per_page)


def video_file_order(session: Session, video_id: int, listing: Listing) -> list[int]:
    """The IDs of all of a video's files, sorted by one of ``FILE_SORTS``."""
    stmt = select(File.id).where(File.video_id == video_id)
    return list(session.scalars(_ordered(stmt, listing, FILE_SORTS[listing.sort], File.id)))


@dataclass(frozen=True, slots=True)
class QueuePosition:
    """Where an item sits in a review queue, for going through a list one by one.

    ``index`` is 1-based and ``None`` when the item no longer needs review; ``total`` counts
    the items that still do.
    """

    index: int | None
    total: int
    previous_id: int | None
    next_id: int | None


def _position(rows: list[tuple[int, bool]], item_id: int) -> QueuePosition:
    """The neighbours of ``item_id`` among ``rows`` of (id, still needs review), in order.

    The item itself is kept in the rows even once it is done, so the items around it stay the
    same after a decision and "next" still means the one that followed it.
    """
    ids = [i for i, pending in rows if pending]
    at = next((n for n, (i, _) in enumerate(rows) if i == item_id), None)
    if at is None:
        return QueuePosition(None, len(ids), None, ids[0] if ids else None)
    before = [i for i, pending in rows[:at] if pending]
    after = [i for i, pending in rows[at + 1 :] if pending]
    return QueuePosition(
        index=len(before) + 1 if rows[at][1] else None,
        total=len(ids),
        previous_id=before[-1] if before else None,
        next_id=after[0] if after else None,
    )


def unidentified_queue(
    session: Session, file_id: int, listing: Listing, filters: FileFilters
) -> QueuePosition:
    """The neighbours of ``file_id`` in the unidentified list as sorted and filtered.

    Takes the same filters as the list, so going through it one by one visits the files that
    list showed. A file that no longer matches them, once assigned or assessed, stays in the
    rows as done, so "next" is still the file that followed it.
    """
    matching = filters.apply(select(File.id)).where(UNIDENTIFIED).correlate(None)
    pending = File.id.in_(matching)
    stmt = select(File.id, pending).where(or_(pending, File.id == file_id))
    ordered = session.execute(_ordered(stmt, listing, FILE_SORTS[listing.sort], File.id))
    return _position([(i, p) for i, p in ordered], file_id)


@dataclass(frozen=True, slots=True)
class Anchor:
    """The sort value a video had when the compare queue opened it.

    Deciding on a video's files can change its own sort value (its easy-call score above all),
    which would move it to another place in the queue while it is being reviewed: "next" would
    no longer be the video that followed it in the list. The queue places the video by this
    value instead, also once the queue has moved on, or a video left with files still to compare
    could come up again later. It travels in the URL as JSON, which keeps numbers, text and null
    apart.
    """

    value: float | int | str | None

    def __str__(self) -> str:
        return json.dumps(self.value)

    @classmethod
    def parse(cls, text: str | None) -> Anchor | None:
        """Lenient parsing: anything but a finite number, a string or null is ignored."""
        if not text:
            return None
        try:
            return cls.of(json.loads(text))
        except ValueError:
            return None

    @classmethod
    def of(cls, value: object) -> Anchor | None:
        """The anchor for a value read from JSON, or ``None`` when it cannot be a sort value."""
        match value:
            case None | str():
                return cls(value)
            case bool():
                return None
            case int() | float() if math.isfinite(value):
                return cls(value)
            case _:
                return None


def queue_anchor(session: Session, video_id: int, listing: Listing) -> Anchor:
    """``video_id``'s current value of the column ``listing`` sorts by."""
    column = VIDEO_SORTS[listing.sort]
    return Anchor(session.scalar(select(column).select_from(Video).where(Video.id == video_id)))


def compare_queue(
    session: Session,
    video_id: int,
    listing: Listing,
    text: str | None = None,
    clip: str | None = None,
    anchors: Mapping[int, Anchor] | None = None,
) -> QueuePosition:
    """The neighbours of ``video_id`` among videos with files to compare, sorted and filtered.

    Takes the same filters as the video list it was opened from, so going through it one by
    one visits the videos that list showed. Videos in ``anchors`` sort by the value there rather
    than their current one.
    """
    stmt = _filter_clip(select(Video.id, _TO_COMPARE), text, clip).where(
        or_(_TO_COMPARE, Video.id == video_id)
    )
    column = VIDEO_SORTS[listing.sort]
    if anchors:
        column = case(
            *(
                (Video.id == held_id, null() if anchor.value is None else literal(anchor.value))
                for held_id, anchor in anchors.items()
            ),
            else_=column,
        )
    ordered = session.execute(_ordered(stmt, listing, column, Video.id))
    return _position([(i, p) for i, p in ordered], video_id)


def browse_videos(
    session: Session,
    listing: Listing,
    *,
    text: str | None = None,
    clip: str | None = None,
    file_filter: str | None = None,
) -> BrowsePage[r.VideoSummary]:
    stmt = _filter_clip(select(Video), text, clip)
    stmt = _filter_video_files(stmt, file_filter)
    rows, total, page = _browse(session, stmt, listing, VIDEO_SORTS[listing.sort], Video.id)
    return BrowsePage([s.video_summary(v) for v in rows], total, page, listing.per_page)


def _filter_video_files[*Ts](stmt: Select[*Ts], file_filter: str | None) -> Select[*Ts]:
    match file_filter:
        case "none":
            return stmt.where(~_has_file())
        case "any":
            return stmt.where(_has_file())
        case "no_accepted":
            return stmt.where(_has_file(), ~_has_file(File.assessment.in_(ACCEPTED_ASSESSMENTS)))
        case "needs_upgrade" | "unreviewed":
            return stmt.where(_has_file(File.assessment == file_filter))
        case "to_compare":
            return stmt.where(_TO_COMPARE)
        case _:
            return stmt


def file_gaps(session: Session, video_ids: list[int]) -> dict[int, FileGap]:
    """Per video, its best file against its worst, when they are far enough apart to rank."""
    if not video_ids:
        return {}
    stmt = (
        select(Video.id, _Best.id, _Worst.id, _PIXEL_RATIO, _BITRATE_RATIO, _GAP)
        .select_from(Video)
        .join(_Best, _Best.id == _BEST_FILE)
        .join(_Worst, _Worst.id == _WORST_FILE)
        .where(Video.id.in_(video_ids), *_HAS_GAP)
    )
    return {row[0]: FileGap(*row[1:]) for row in session.execute(stmt)}


def assessment_counts(session: Session, video_ids: list[int]) -> dict[int, dict[str, int]]:
    """Per video, how many files have each assessment, in the order of ``ASSESSMENTS``."""
    out: dict[int, dict[str, int]] = {v: {} for v in video_ids}
    if not video_ids:
        return out
    stmt = (
        select(File.video_id, File.assessment, func.count(File.id))
        .where(File.video_id.in_(video_ids))
        .group_by(File.video_id, File.assessment)
    )
    for video_id, assessment, count in session.execute(stmt):
        if video_id is not None:
            out[video_id][assessment] = count
    return {v: {a: counts[a] for a in ASSESSMENTS if a in counts} for v, counts in out.items()}


@dataclass(frozen=True, slots=True)
class UnreviewedSize:
    """The known sizes of a video's unreviewed files added up, and how many are not known."""

    known: int | None
    unknown: int


def unreviewed_sizes(session: Session, video_ids: list[int]) -> dict[int, UnreviewedSize]:
    """Per video with unreviewed files, what they add up to."""
    if not video_ids:
        return {}
    stmt = (
        select(
            File.video_id,
            func.sum(File.byte_size),
            func.count(File.id) - func.count(File.byte_size),
        )
        .where(File.video_id.in_(video_ids), File.assessment == "unreviewed")
        .group_by(File.video_id)
    )
    return {
        video_id: UnreviewedSize(known, unknown)
        for video_id, known, unknown in session.execute(stmt)
        if video_id is not None
    }


def same_stream_counts(session: Session, video_ids: list[int]) -> dict[int, int]:
    """Per video, how many unreviewed files share a video stream with another file; videos
    where none does are left out."""
    if not video_ids:
        return {}
    stmt = select(Video.id, SAME_STREAM_COUNT).where(Video.id.in_(video_ids))
    return {video_id: count for video_id, count in session.execute(stmt) if count}


# ---------------------------------------------------------------- origins


@dataclass(frozen=True, slots=True)
class OriginRow:
    """An origin with what its file associations add up to."""

    id: int
    kind: str
    value: str
    labels: list[str]
    file_count: int
    assessments: dict[str, int]
    last_added: datetime | None
    warning: str | None


def browse_origins(
    session: Session,
    listing: Listing,
    *,
    text: str | None = None,
    kind: str | None = None,
    assessment: str | None = None,
    warned: bool = False,
) -> BrowsePage[OriginRow]:
    """Origins matching every filter given; ``text`` searches values, labels, and warnings,
    and ``warned`` keeps only origins with a warning."""
    stmt = select(Origin)
    if text:
        stmt = stmt.where(
            or_(
                Origin.value.contains(text, autoescape=True),
                exists().where(
                    FileOrigin.origin_id == Origin.id,
                    FileOrigin.label.contains(text, autoescape=True),
                ),
                exists().where(
                    OriginWarning.origin_id == Origin.id,
                    OriginWarning.warning.contains(text, autoescape=True),
                ),
            )
        )
    if warned:
        stmt = stmt.where(exists().where(OriginWarning.origin_id == Origin.id))
    if kind:
        stmt = stmt.where(Origin.kind == kind)
    if assessment:
        stmt = stmt.where(
            exists().where(
                FileOrigin.origin_id == Origin.id,
                File.id == FileOrigin.file_id,
                File.assessment == assessment,
            )
        )
    rows, total, page = _browse(session, stmt, listing, ORIGIN_SORTS[listing.sort], Origin.id)
    return BrowsePage(_origin_rows(session, rows), total, page, listing.per_page)


def _origin_rows(session: Session, origins: list[Origin]) -> list[OriginRow]:
    ids = [o.id for o in origins]
    counts: dict[int, dict[str, int]] = {i: {} for i in ids}
    labels: dict[int, list[str]] = {i: [] for i in ids}
    added: dict[int, datetime | None] = dict.fromkeys(ids)
    warnings: dict[int, str] = {}
    if ids:
        warnings = dict(
            session.execute(
                select(OriginWarning.origin_id, OriginWarning.warning).where(
                    OriginWarning.origin_id.in_(ids)
                )
            ).all()
        )
        grouped = (
            select(FileOrigin.origin_id, File.assessment, func.count(File.id))
            .join(File, File.id == FileOrigin.file_id)
            .where(FileOrigin.origin_id.in_(ids))
            .group_by(FileOrigin.origin_id, File.assessment)
        )
        for origin_id, assessment, count in session.execute(grouped):
            counts[origin_id][assessment] = count
        details = (
            select(FileOrigin.origin_id, FileOrigin.label, FileOrigin.added_at)
            .where(FileOrigin.origin_id.in_(ids))
            .order_by(FileOrigin.added_at, FileOrigin.file_id)
        )
        for origin_id, label, added_at in session.execute(details):
            if label and label not in labels[origin_id]:
                labels[origin_id].append(label)
            added[origin_id] = added_at
    return [
        OriginRow(
            id=o.id,
            kind=o.kind,
            value=o.value,
            labels=labels[o.id],
            file_count=sum(counts[o.id].values()),
            assessments={a: counts[o.id][a] for a in ASSESSMENTS if a in counts[o.id]},
            last_added=added[o.id],
            warning=warnings.get(o.id),
        )
        for o in origins
    ]


@dataclass(frozen=True, slots=True)
class OriginUse:
    """One file's association with an origin."""

    file: r.FileSummary
    filename: str
    video_name: str | None
    label: str | None
    notes: str | None
    added_at: datetime
    names_here: list[str]


def origin_detail(
    session: Session, origin_id: int, listing: Listing
) -> tuple[Origin, OriginWarning | None, list[OriginUse]]:
    """An origin, its warning if it has one, and all the files from it, sorted by one of
    ``ORIGIN_FILE_SORTS``; the page number and size are not used."""
    origin = session.get(Origin, origin_id)
    if origin is None:
        raise not_found("origin", origin_id)
    warning = session.get(OriginWarning, origin_id)
    stmt = (
        select(FileOrigin, File)
        .join(File, File.id == FileOrigin.file_id)
        .where(FileOrigin.origin_id == origin_id)
    )
    ordered = _ordered(stmt, listing, ORIGIN_FILE_SORTS[listing.sort], File.id)
    rows = [(association, file) for association, file in session.execute(ordered)]
    files = [file for _, file in rows]
    first_names = q.first_filenames(session, (f.id for f in files))
    video_names = q.video_names(session, (f.video_id for f in files))
    names_here: dict[int, list[str]] = {f.id: [] for f in files}
    for file_id, filename in session.execute(
        select(FileOriginFilename.file_id, FileOriginFilename.filename)
        .where(FileOriginFilename.origin_id == origin_id)
        .order_by(FileOriginFilename.filename)
    ):
        names_here[file_id].append(filename)
    uses = [
        OriginUse(
            file=s.file_summary(file),
            filename=first_names[file.id],
            video_name=None if file.video_id is None else video_names[file.video_id],
            label=association.label,
            notes=association.notes,
            added_at=association.added_at,
            names_here=names_here[file.id],
        )
        for association, file in rows
    ]
    return origin, warning, uses


@dataclass(frozen=True, slots=True)
class AttentionCounts:
    videos: int
    files: int
    unidentified: int
    unreviewed: int
    provisional: int
    needs_upgrade: int
    clips_without_source: int
    to_compare: int


def attention_counts(session: Session) -> AttentionCounts:
    def files(**filters: Any) -> int:
        return _count(session, filter_files(select(File.id), **filters))

    return AttentionCounts(
        videos=_count(session, select(Video.id)),
        files=files(),
        unidentified=_count(session, select(File.id).where(UNIDENTIFIED)),
        unreviewed=files(assessment="unreviewed"),
        provisional=files(provisional=True),
        needs_upgrade=files(assessment="needs_upgrade"),
        clips_without_source=_count(
            session, filter_videos(select(Video.id), None, None, source_missing=True)
        ),
        to_compare=_count(session, _filter_video_files(select(Video.id), "to_compare")),
    )


def recent_unidentified(session: Session, limit: int = 10) -> list[r.FileSummary]:
    stmt = select(File).where(UNIDENTIFIED).order_by(File.id.desc()).limit(limit)
    return [s.file_summary(f) for f in session.scalars(stmt)]


def rejected_unidentified_count(session: Session, filters: FileFilters) -> int:
    """How many files rejected without being identified match ``filters`` otherwise."""
    rejected = replace(filters, video=UNIDENTIFIED_FILTER, assessment="rejected")
    return _count(session, rejected.apply(select(File.id)))
