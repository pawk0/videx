"""Browser catalog listings: sortable, numbered pages with totals, and attention counts.

The JSON API keeps its stable keyset cursors (docs/API.md section 4); these offset pages are
for people browsing the catalog, where jumping back and seeing totals matter more than
stability under concurrent edits.
"""

import math
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Select, SQLColumnExpression, func, select
from sqlalchemy.orm import Session

from videx_contracts.api import resources as r
from videx_server.db.models import File, Video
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
VIDEO_SORTS: dict[str, SQLColumnExpression[Any]] = {
    "id": Video.id,
    "name": func.lower(Video.name),
    "clip": Video.clip_classification,
    "source": Video.source_video_id,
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


def _browse[M: (File, Video)](
    session: Session,
    stmt: Select[M],
    listing: Listing,
    column: SQLColumnExpression[Any],
    tie_breaker: SQLColumnExpression[Any],
) -> tuple[list[M], int, int]:
    total = _count(session, stmt)
    pages = max(1, math.ceil(total / listing.per_page))
    page = min(listing.page, pages)  # A stale link past the end shows the last page.
    order = column.desc() if listing.descending else column.asc()
    ordered = stmt.order_by(
        order.nulls_last(), tie_breaker.desc() if listing.descending else tie_breaker
    )
    rows = list(
        session.scalars(ordered.offset((page - 1) * listing.per_page).limit(listing.per_page))
    )
    return rows, total, page


def browse_files(
    session: Session,
    listing: Listing,
    *,
    text: str | None = None,
    unassigned: bool | None = None,
    assessment: str | None = None,
    provisional: bool | None = None,
) -> BrowsePage[r.FileSummary]:
    stmt = filter_files(
        select(File),
        text=text,
        unassigned=unassigned,
        assessment=assessment,
        provisional=provisional,
    )
    rows, total, page = _browse(session, stmt, listing, FILE_SORTS[listing.sort], File.id)
    return BrowsePage([s.file_summary(f) for f in rows], total, page, listing.per_page)


def browse_videos(
    session: Session,
    listing: Listing,
    *,
    text: str | None = None,
    clip_classification: str | None = None,
    source_missing: bool | None = None,
) -> BrowsePage[r.VideoSummary]:
    stmt = filter_videos(select(Video), text, clip_classification, source_missing)
    rows, total, page = _browse(session, stmt, listing, VIDEO_SORTS[listing.sort], Video.id)
    return BrowsePage([s.video_summary(v) for v in rows], total, page, listing.per_page)


@dataclass(frozen=True, slots=True)
class AttentionCounts:
    videos: int
    files: int
    unidentified: int
    unreviewed: int
    provisional: int
    needs_upgrade: int
    clips_without_source: int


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
    )


def recent_unidentified(session: Session, limit: int = 10) -> list[r.FileSummary]:
    stmt = filter_files(select(File), unassigned=True).order_by(File.id.desc()).limit(limit)
    return [s.file_summary(f) for f in session.scalars(stmt)]
