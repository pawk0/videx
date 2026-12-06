"""What the browser pages show, read from the catalog (docs/DESIGN.md "Catalog views").

A personal catalog fits in memory, so lists are filtered and sorted in Python: simpler to read
than correlated SQL, and fast enough for tens of thousands of files.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from videx.server import matching
from videx.server.catalog import ACCEPTED, components_of, get_video, names_of
from videx.server.db import Component, File, Filename, Origin, Video
from videx.wire import ASSESSMENTS

DURATION_FLAG_US = 2_000_000
COMPARED = ("pixels", "bitrate", "size")


def pixels(file: File) -> int | None:
    return file.width * file.height if file.width and file.height else None


def best_first(file: File) -> tuple[bool, int, bool, int, int]:
    """Most pixels, then highest bitrate, then lowest number; unknown values sort last."""
    p, b = pixels(file), file.bitrate_bps
    return (p is None, -(p or 0), b is None, -(b or 0), file.id)


@dataclass(frozen=True, slots=True)
class Queue:
    """A one-by-one walk through ``ids`` (videos to compare, or unidentified files)."""

    ids: list[int]
    current: int

    @property
    def at(self) -> int:
        return self.ids.index(self.current) if self.current in self.ids else 0

    @property
    def previous(self) -> int | None:
        return self.ids[self.at - 1] if self.current in self.ids and self.at > 0 else None

    @property
    def next(self) -> int | None:
        following = self.ids[self.at + 1 :] if self.current in self.ids else self.ids
        return following[0] if following else None


@dataclass(frozen=True, slots=True)
class Gap:
    """A video's best file against its worst: the easier the call, the larger ``score``."""

    best: int
    worst: int
    pixels: float
    bitrate: float | None  # Only between files of the same known codec.
    score: float


def easy_call(files: list[File]) -> Gap | None:
    known = [f for f in files if f.assessment in (*ACCEPTED, "unreviewed") and pixels(f)]
    ranked = sorted((f for f in known if f.bitrate_bps), key=best_first)
    if len(ranked) < 2:
        return None
    best, worst = ranked[0], ranked[-1]
    pixel_ratio = (pixels(best) or 1) / (pixels(worst) or 1)
    bitrate = None
    if best.video_codec and best.video_codec == worst.video_codec:
        bitrate = (best.bitrate_bps or 1) / (worst.bitrate_bps or 1)
    score = max(pixel_ratio, bitrate or 1.0)
    if score <= 1 or (bitrate is not None and bitrate < 1):
        return None  # The better picture has the lower bitrate: a trade-off, not an easy call.
    return Gap(best.id, worst.id, pixel_ratio, bitrate, score)


@dataclass(frozen=True, slots=True)
class Comparison:
    """Unreviewed files beside the accepted ones (or each other), to decide which to keep."""

    accepted: list[File]
    unreviewed: list[File]
    best: dict[int, set[str]]  # The columns in which a file has the highest value.
    watch: dict[int, list[int]]  # The files each unreviewed one is compared with.
    flags: dict[int, dict[str, str]]  # Per file: duration, codec or scan type unlike its peers.
    names: dict[int, str]

    @property
    def files(self) -> list[File]:
        return [*self.accepted, *self.unreviewed]


def to_compare(files: list[File]) -> bool:
    unreviewed = sum(f.assessment == "unreviewed" for f in files)
    accepted = sum(f.assessment in ACCEPTED for f in files)
    return unreviewed > 0 and unreviewed + accepted >= 2


def _span(micros: int) -> str:
    seconds = round(micros / 1_000_000)
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60}:{seconds % 60:02d}"


def _flags(file: File, peers: list[File]) -> dict[str, str]:
    flags: dict[str, str] = {}
    timed = [p for p in peers if p.duration_us is not None]
    if file.duration_us is not None and timed:
        mine = file.duration_us
        close = min(timed, key=lambda p: abs(mine - (p.duration_us or 0)))
        difference = mine - (close.duration_us or 0)
        if abs(difference) > DURATION_FLAG_US:
            way = "shorter" if difference < 0 else "longer"
            flags["duration"] = f"{_span(abs(difference))} {way} than #{close.id}"
    for key, value in (("codec", file.video_codec), ("scan", file.scan_type)):
        theirs = [
            (p.id, v) for p in peers if (v := p.video_codec if key == "codec" else p.scan_type)
        ]
        if value and theirs and all(v.lower() != value.lower() for _, v in theirs):
            flags[key] = ", ".join(f"#{i} is {v}" for i, v in theirs)
    return flags


def comparison(session: Session, files: list[File]) -> Comparison | None:
    if not to_compare(files):
        return None
    accepted = [f for f in files if f.assessment in ACCEPTED]
    unreviewed = sorted((f for f in files if f.assessment == "unreviewed"), key=best_first)
    shown = [*accepted, *unreviewed]
    best: dict[int, set[str]] = {f.id: set() for f in shown}
    for column in COMPARED:
        values = {f.id: v for f in shown if (v := _value(f, column))}
        if len(set(values.values())) > 1:
            top = max(values.values())
            for file_id in (i for i, v in values.items() if v == top):
                best[file_id].add(column)
    watch = {f.id: [g.id for g in (accepted or unreviewed) if g.id != f.id] for f in unreviewed}
    by_id = {f.id: f for f in shown}
    flags = {f.id: _flags(f, [by_id[i] for i in watch[f.id]]) for f in unreviewed}
    names = {f.id: (names_of(session, f.id) or [""])[0] for f in shown}
    return Comparison(accepted, unreviewed, best, watch, flags, names)


def _value(file: File, column: str) -> int | None:
    return {"pixels": pixels(file), "bitrate": file.bitrate_bps, "size": file.byte_size}[column]


# ---------------------------------------------------------------- videos list


@dataclass(slots=True)
class VideoRow:
    video: Video
    files: list[File] = field(default_factory=list[File])

    @property
    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = defaultdict(int)
        for file in self.files:
            counts[file.assessment] += 1
        return counts

    @property
    def gap(self) -> Gap | None:
        return easy_call(self.files)


VIDEO_FILTERS = {
    "none": "Without files",
    "any": "With files",
    "no_accepted": "No kept file",
    "needs_upgrade": "Has a file needing upgrade",
    "unreviewed": "Has an unreviewed file",
    "to_compare": "Files to compare",
}


def _keeps(row: VideoRow, files: str) -> bool:
    assessments = {f.assessment for f in row.files}
    return {
        "none": not row.files,
        "any": bool(row.files),
        "no_accepted": bool(row.files) and not assessments & set(ACCEPTED),
        "needs_upgrade": "needs_upgrade" in assessments,
        "unreviewed": "unreviewed" in assessments,
        "to_compare": to_compare(row.files),
    }.get(files, True)


def video_rows(session: Session, text: str, clip: str, files: str) -> list[VideoRow]:
    """Videos matching the filters; ``files`` is a key of ``VIDEO_FILTERS`` or empty."""
    query = select(Video).order_by(Video.id)
    if text:
        query = query.where(Video.name.icontains(text))
    if clip == "missing_source":
        query = query.where(Video.clip_classification == "clip", Video.source_video_id.is_(None))
    elif clip:
        query = query.where(Video.clip_classification == clip)
    rows = {v.id: VideoRow(v) for v in session.scalars(query)}
    for file in session.scalars(select(File).where(File.video_id.in_(list(rows)))):
        rows[file.video_id or 0].files.append(file)
    return [r for r in rows.values() if _keeps(r, files)]


def queue_key(row: VideoRow) -> tuple[float, int]:
    """Compare-queue order: the easiest call first, then by number."""
    gap = row.gap
    return (-(gap.score if gap else 0.0), row.video.id)


def compare_queue(session: Session) -> list[int]:
    return [r.video.id for r in sorted(video_rows(session, "", "", "to_compare"), key=queue_key)]


def sort_videos(rows: list[VideoRow], sort: str) -> list[VideoRow]:
    match sort:
        case "name":
            return sorted(rows, key=lambda r: (r.video.name.casefold(), r.video.id))
        case "files":
            return sorted(rows, key=lambda r: (-len(r.files), r.video.id))
        case "gap":
            return sorted(rows, key=queue_key)
        case _:
            return rows  # Already in number order.


@dataclass(frozen=True, slots=True)
class Links:
    """How a video is tied to others, both ways."""

    source: Video | None
    components: list[tuple[Component, Video]]
    clips: list[Video]  # Clips taken from it.
    used_in: list[Video]  # Combined videos that list it.


def links(session: Session, video: Video) -> Links:
    source = session.get(Video, video.source_video_id) if video.source_video_id else None
    parts = [
        (c, get_video(session, c.component_video_id)) for c in components_of(session, video.id)
    ]
    clips = select(Video).where(Video.source_video_id == video.id)
    users = select(Component.video_id).where(Component.component_video_id == video.id)
    used_in = select(Video).where(Video.id.in_(users))
    return Links(source, parts, list(session.scalars(clips)), list(session.scalars(used_in)))


# ---------------------------------------------------------------- files list

FILE_VIEWS = {
    "all": "All files",
    "unidentified": "Unidentified",
    "unreviewed": "Unreviewed",
    "kept": "Kept",
    "needs_upgrade": "Needs upgrade",
    "superseded": "Superseded",
    "rejected": "Rejected",
}
FILE_SORTS = {
    "id": File.id,
    "size": File.byte_size,
    "duration": File.duration_us,
    "resolution": File.width * File.height,
}


def file_query(view: str, text: str, video: int | None, sort: str) -> Select[File]:
    query = select(File)
    if view == "unidentified":
        query = query.where(File.video_id.is_(None))
    elif view in ASSESSMENTS:
        query = query.where(File.assessment == view)
    if video is not None:
        query = query.where(File.video_id == video)
    if text:
        named = select(Filename.file_id).where(Filename.filename.icontains(text))
        found = select(Origin.file_id).where(Origin.origin.icontains(text))
        query = query.where(File.id.in_(named) | File.id.in_(found))
    column = FILE_SORTS.get(sort.removeprefix("-"), File.id)
    return query.order_by(column.desc() if sort.startswith("-") else column, File.id)


def unidentified_ids(session: Session) -> list[int]:
    return list(session.scalars(select(File.id).where(File.video_id.is_(None)).order_by(File.id)))


def first_names(session: Session, ids: Iterable[int]) -> dict[int, str]:
    names: dict[int, str] = {}
    query = select(Filename.file_id, Filename.filename).where(Filename.file_id.in_(list(ids)))
    for file_id, name in session.execute(query.order_by(Filename.filename)):
        names.setdefault(file_id, name)
    return names


# ---------------------------------------------------------------- possible matches


@dataclass(frozen=True, slots=True)
class Suggestion:
    video: Video
    score: int  # Percent.
    same_duration: bool
    accepted: list[int]  # Files the unidentified one can be compared with, then decided on.
    unreviewed: list[int]


def suggestions(session: Session, file: File) -> list[Suggestion]:
    names: dict[int, list[matching.Name]] = defaultdict(list)
    durations: dict[int, list[int]] = defaultdict(list)
    members: dict[int, list[File]] = defaultdict(list)
    videos = {v.id: v for v in session.scalars(select(Video))}
    for video in videos.values():
        names[video.id].append(matching.normalize(video.name))
    assigned = select(File).where(File.video_id.is_not(None))
    for other in session.scalars(assigned):
        members[other.video_id or 0].append(other)
        if other.duration_us is not None:
            durations[other.video_id or 0].append(other.duration_us)
    query = select(Filename.filename, File.video_id).join(File, File.id == Filename.file_id)
    for name, video_id in session.execute(query.where(File.video_id.is_not(None))):
        names[video_id or 0].append(matching.normalize(name))
    own = [matching.normalize(n) for n in names_of(session, file.id)]
    candidates = [matching.Candidate(i, names[i], durations[i]) for i in videos]
    return [
        Suggestion(
            videos[m.video_id],
            round(m.score * 100),
            m.same_duration,
            [f.id for f in members[m.video_id] if f.assessment in ACCEPTED],
            [f.id for f in members[m.video_id] if f.assessment == "unreviewed"],
        )
        for m in matching.suggest(own, file.duration_us, candidates)
    ]
