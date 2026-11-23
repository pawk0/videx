"""Browser catalog listings: sortable, numbered pages with totals, and attention counts.

The JSON API keeps its stable keyset cursors (docs/API.md section 4); these offset pages are
for people browsing the catalog, where jumping back and seeing totals matter more than
stability under concurrent edits.
"""

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Select, SQLColumnExpression, exists, func, or_, select
from sqlalchemy.orm import Session, load_only

from videx_contracts.api import resources as r
from videx_contracts.common import ASSESSMENTS
from videx_server.db.models import File, FileOrigin, FileOriginFilename, Origin, Video
from videx_server.errors import not_found
from videx_server.services import queries as q
from videx_server.services import serialize as s
from videx_server.services.reads import filter_files, filter_videos

PER_PAGE_CHOICES = (25, 50, 100, 200)
DEFAULT_PER_PAGE = 50

FILE_SORTS: dict[str, SQLColumnExpression[Any]] = {
    "id": File.id,
    "video": File.video_id,
    "assessment": File.assessment,
    "resolution": File.width * File.height,
    "duration": File.duration_us,
    "size": File.byte_size,
}
_VIDEO_FILE_COUNT = (
    select(func.count(File.id)).where(File.video_id == Video.id).correlate(Video).scalar_subquery()
)
VIDEO_SORTS: dict[str, SQLColumnExpression[Any]] = {
    "id": Video.id,
    "name": func.lower(Video.name),
    "clip": Video.clip_classification,
    "source": Video.source_video_id,
    "files": _VIDEO_FILE_COUNT,
}
# Filters on a video's files, for the video list: label and the condition it applies.
_ACCEPTED = ("kept", "needs_upgrade")
VIDEO_FILE_FILTERS: dict[str, str] = {
    "none": "Without files",
    "any": "With files",
    "no_accepted": "No kept file",
    "needs_upgrade": "Has a file needing upgrade",
    "unreviewed": "Has an unreviewed file",
    "to_compare": "Unreviewed file beside a kept one",
}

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
ORIGIN_SORTS: dict[str, SQLColumnExpression[Any]] = {
    "id": Origin.id,
    "kind": Origin.kind,
    "value": func.lower(Origin.value),
    "files": _ORIGIN_FILE_COUNT,
    "added": _ORIGIN_LAST_ADDED,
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


def _count[T](session: Session, stmt: Select[T]) -> int:
    subquery = stmt.order_by(None).subquery()
    return session.scalar(select(func.count()).select_from(subquery)) or 0


def _ordered[T](
    stmt: Select[T],
    listing: Listing,
    column: SQLColumnExpression[Any],
    tie_breaker: SQLColumnExpression[Any],
) -> Select[T]:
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


def browse_files(
    session: Session,
    listing: Listing,
    *,
    text: str | None = None,
    video_id: int | None = None,
    unassigned: bool | None = None,
    assessment: str | None = None,
    provisional: bool | None = None,
) -> BrowsePage[r.FileSummary]:
    stmt = filter_files(
        select(File),
        text=text,
        video_id=video_id,
        unassigned=unassigned,
        assessment=assessment,
        provisional=provisional,
    )
    rows, total, page = _browse(session, stmt, listing, FILE_SORTS[listing.sort], File.id)
    return BrowsePage([s.file_summary(f) for f in rows], total, page, listing.per_page)


@dataclass(frozen=True, slots=True)
class QueuePosition:
    """Where a file sits in the unidentified list, for reviewing files one by one.

    ``index`` is 1-based and ``None`` when the file is no longer unidentified; ``total``
    counts the unidentified files only.
    """

    index: int | None
    total: int
    previous_id: int | None
    next_id: int | None


def unidentified_queue(
    session: Session, file_id: int, listing: Listing, text: str | None = None
) -> QueuePosition:
    """The neighbours of ``file_id`` in the unidentified list as sorted and filtered.

    The file itself is kept in the ordering even once it has a video, so the files around
    it stay the same after an assignment and "next" still means the one that followed it.
    """
    stmt = (
        filter_files(select(File), text=text)
        .where(or_(File.video_id.is_(None), File.id == file_id))
        .options(load_only(File.id, File.video_id))
    )
    ordered = list(session.scalars(_ordered(stmt, listing, FILE_SORTS[listing.sort], File.id)))
    ids = [f.id for f in ordered if f.video_id is None]
    at = next((i for i, f in enumerate(ordered) if f.id == file_id), None)
    if at is None:
        return QueuePosition(None, len(ids), None, ids[0] if ids else None)
    before = [f.id for f in ordered[:at] if f.video_id is None]
    after = [f.id for f in ordered[at + 1 :] if f.video_id is None]
    current = ordered[at].video_id is None
    return QueuePosition(
        index=len(before) + 1 if current else None,
        total=len(ids),
        previous_id=before[-1] if before else None,
        next_id=after[0] if after else None,
    )


def browse_videos(
    session: Session,
    listing: Listing,
    *,
    text: str | None = None,
    clip_classification: str | None = None,
    source_missing: bool | None = None,
    file_filter: str | None = None,
) -> BrowsePage[r.VideoSummary]:
    stmt = filter_videos(select(Video), text, clip_classification, source_missing)
    stmt = _filter_video_files(stmt, file_filter)
    rows, total, page = _browse(session, stmt, listing, VIDEO_SORTS[listing.sort], Video.id)
    return BrowsePage([s.video_summary(v) for v in rows], total, page, listing.per_page)


def _filter_video_files[T](stmt: Select[T], file_filter: str | None) -> Select[T]:
    def having(*conditions: Any) -> Any:
        return exists().where(File.video_id == Video.id, *conditions)

    match file_filter:
        case "none":
            return stmt.where(~having())
        case "any":
            return stmt.where(having())
        case "no_accepted":
            return stmt.where(having(), ~having(File.assessment.in_(_ACCEPTED)))
        case "needs_upgrade" | "unreviewed":
            return stmt.where(having(File.assessment == file_filter))
        case "to_compare":
            return stmt.where(
                having(File.assessment == "unreviewed"), having(File.assessment.in_(_ACCEPTED))
            )
        case _:
            return stmt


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


def browse_origins(
    session: Session,
    listing: Listing,
    *,
    text: str | None = None,
    kind: str | None = None,
    assessment: str | None = None,
) -> BrowsePage[OriginRow]:
    stmt = select(Origin)
    if text:
        stmt = stmt.where(
            or_(
                Origin.value.contains(text, autoescape=True),
                exists().where(
                    FileOrigin.origin_id == Origin.id,
                    FileOrigin.label.contains(text, autoescape=True),
                ),
            )
        )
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
    if ids:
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
            .order_by(FileOrigin.added_at)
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


def origin_detail(session: Session, origin_id: int) -> tuple[Origin, list[OriginUse]]:
    origin = session.get(Origin, origin_id)
    if origin is None:
        raise not_found("origin", origin_id)
    stmt = (
        select(FileOrigin, File)
        .join(File, File.id == FileOrigin.file_id)
        .where(FileOrigin.origin_id == origin_id)
        .order_by(FileOrigin.added_at.desc(), File.id.desc())
    )
    uses: list[OriginUse] = []
    for association, file in session.execute(stmt):
        names_here = list(
            session.scalars(
                select(FileOriginFilename.filename)
                .where(
                    FileOriginFilename.file_id == file.id,
                    FileOriginFilename.origin_id == origin_id,
                )
                .order_by(FileOriginFilename.filename)
            )
        )
        uses.append(
            OriginUse(
                file=s.file_summary(file),
                filename=(q.filenames_of(session, file.id) or [""])[0],
                video_name=None
                if file.video_id is None
                else q.get_video(session, file.video_id).name,
                label=association.label,
                notes=association.notes,
                added_at=association.added_at,
                names_here=names_here,
            )
        )
    return origin, uses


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
        unidentified=files(unassigned=True),
        unreviewed=files(assessment="unreviewed"),
        provisional=files(provisional=True),
        needs_upgrade=files(assessment="needs_upgrade"),
        clips_without_source=_count(
            session, filter_videos(select(Video.id), None, None, source_missing=True)
        ),
        to_compare=_count(session, _filter_video_files(select(Video.id), "to_compare")),
    )


def recent_unidentified(session: Session, limit: int = 10) -> list[r.FileSummary]:
    stmt = filter_files(select(File), unassigned=True).order_by(File.id.desc()).limit(limit)
    return [s.file_summary(f) for f in session.scalars(stmt)]
