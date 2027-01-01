"""The search box: videos, files and origins found together (docs/DESIGN.md "Catalog views").

Text is looked for as the lists' own search does, through the same queries, so the list a group
links to holds the matches it counts. A record's number, or a file's hash or identity tag, finds
that record too, ahead of the text matches.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from videx_contracts.api import resources as r
from videx_server.db.models import File, FileFilename, Video
from videx_server.services import browse, pick
from videx_server.services import queries as q
from videx_server.services import serialize as s

# Unlike a picker's, a number must be all there is: a name can start with one.
_NUMBER_RE = re.compile(r"([v#]?)(\d{1,18})", re.IGNORECASE)

# The order of each group's matches, which the list it links to keeps.
_BY_NAME = browse.Listing(sort="name")
_NEWEST_FIRST = browse.Listing(descending=True)
_BY_VALUE = browse.Listing(sort="value")


@dataclass(frozen=True, slots=True)
class Hit:
    id: int
    label: str
    details: list[str]
    assessment: str | None = None
    warning: str | None = None


@dataclass(frozen=True, slots=True)
class Group:
    """What was found of one ``kind`` of record, which is also the path of its pages.

    ``total`` counts the text matches, which the list in the order of ``listing`` holds; ``more``
    is whether some of them are not among ``hits``."""

    kind: str
    listing: browse.Listing
    hits: list[Hit]
    total: int
    more: bool


@dataclass(frozen=True, slots=True)
class Results:
    text: str
    groups: list[Group] = field(default_factory=list)

    @property
    def only(self) -> tuple[str, int] | None:
        """The kind and number of the record found, when there is just one."""
        found = [(group.kind, hit.id) for group in self.groups for hit in group.hits]
        return found[0] if len(found) == 1 and not any(g.more for g in self.groups) else None


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _merge[T: (r.VideoSummary, r.FileSummary)](
    direct: Sequence[T], page: browse.BrowsePage[T], limit: int
) -> tuple[list[T], bool]:
    """``direct`` finds, then the text matches, up to ``limit``; and whether text matches are
    left out."""
    shown = list({item.id: item for item in (*direct, *page.items)}.values())[:limit]
    matches = {item.id for item in page.items}
    return shown, page.total > sum(item.id in matches for item in shown)


def _videos(session: Session, text: str, number: int | None, limit: int) -> Group:
    video = None if number is None else session.get(Video, number)
    direct = [] if video is None else [s.video_summary(video)]
    page = browse.browse_videos(
        session, replace(_BY_NAME, per_page=limit), browse.VideoFilters(text)
    )
    shown, more = _merge(direct, page, limit)
    counts = q.file_counts(session, (v.id for v in shown))
    hits = [
        Hit(
            v.id,
            pick.video_label(v.id, v.name),
            [
                _count(counts[v.id], "file"),
                *(["clip"] if v.clip_classification == "clip" else []),
                *(["not wanted"] if v.not_wanted else []),
            ],
        )
        for v in shown
    ]
    return Group("videos", _BY_NAME, hits, page.total, more)


def _files(session: Session, text: str, number: int | None, limit: int) -> Group:
    file = None if number is None else session.get(File, number)
    direct = [] if file is None else [file]
    direct += pick.files_by_hash(session, text)
    page = browse.browse_files(
        session, replace(_NEWEST_FIRST, per_page=limit), browse.FileFilters(text=text)
    )
    shown, more = _merge([s.file_summary(f) for f in direct], page, limit)
    ids = [f.id for f in shown]
    # A file can have many names: show the one that matches, where one does.
    matching = select(FileFilename.file_id, func.min(FileFilename.filename)).where(
        FileFilename.file_id.in_(ids), q.filename_contains(text)
    )
    names = {
        **q.first_filenames(session, ids),
        **dict(session.execute(matching.group_by(FileFilename.file_id)).all()),
    }
    video_names = q.video_names(session, (f.video_id for f in shown))
    hits = [
        Hit(
            f.id,
            pick.file_label(f.id, names[f.id]),
            [
                "unidentified"
                if f.video_id is None
                else pick.video_label(f.video_id, video_names[f.video_id]),
                *(["provisional"] if f.is_provisional else []),
            ],
            assessment=f.assessment,
        )
        for f in shown
    ]
    return Group("files", _NEWEST_FIRST, hits, page.total, more)


def _origins(session: Session, text: str, limit: int) -> Group:
    page = browse.browse_origins(session, replace(_BY_VALUE, per_page=limit), text=text)
    hits = [
        Hit(o.id, o.value, [*o.labels, _count(o.file_count, "file")], warning=o.warning)
        for o in page.items
    ]
    return Group("origins", _BY_VALUE, hits, page.total, page.total > len(hits))


def search(session: Session, text: str, limit: int) -> Results:
    """Up to ``limit`` records of each kind for ``text``; kinds without any are left out.

    ``v42`` is video 42, ``#42`` file 42, and ``42`` either."""
    text = text.strip()
    if not text:
        return Results(text)
    match = _NUMBER_RE.fullmatch(text)
    prefix, number = (match[1].lower(), int(match[2])) if match else ("", None)
    groups = (
        _videos(session, text, None if prefix == "#" else number, limit),
        _files(session, text, None if prefix == "v" else number, limit),
        _origins(session, text, limit),
    )
    return Results(text, [group for group in groups if group.hits])
