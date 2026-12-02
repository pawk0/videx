"""Small query helpers shared by services."""

from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from videx_server.db.models import (
    File,
    FileFilename,
    FileOrigin,
    FileOriginFilename,
    FileParent,
    Origin,
    RenameEvent,
    Video,
    VideoComponent,
)
from videx_server.errors import not_found, revision_conflict


def get_video(session: Session, video_id: int) -> Video:
    video = session.get(Video, video_id)
    if video is None:
        raise not_found("video", video_id)
    return video


def get_file(session: Session, file_id: int) -> File:
    file = session.get(File, file_id)
    if file is None:
        raise not_found("file", file_id)
    return file


def check_revision(owner: File | Video, expected: int) -> None:
    if owner.revision != expected:
        kind = "file" if isinstance(owner, File) else "video"
        raise revision_conflict(kind, owner.id, owner.revision)


def file_by_fingerprint(session: Session, algorithm: str, full_hash: str, size: int) -> File | None:
    return session.scalars(
        select(File).where(
            File.hash_algorithm == algorithm, File.full_hash == full_hash, File.byte_size == size
        )
    ).one_or_none()


def filenames_of(session: Session, file_id: int) -> list[str]:
    return list(
        session.scalars(
            select(FileFilename.filename)
            .where(FileFilename.file_id == file_id)
            .order_by(FileFilename.filename)
        )
    )


def first_filenames(session: Session, file_ids: Iterable[int]) -> dict[int, str]:
    """Each file's first encountered name in ``filenames_of`` order, in one query.

    Every requested ID is a key; a file without names maps to ``""``.
    """
    ids = sorted(set(file_ids))
    out = dict.fromkeys(ids, "")
    if ids:
        for file_id, name in session.execute(
            select(FileFilename.file_id, func.min(FileFilename.filename))
            .where(FileFilename.file_id.in_(ids))
            .group_by(FileFilename.file_id)
        ):
            out[file_id] = name
    return out


def video_names(session: Session, video_ids: Iterable[int | None]) -> dict[int, str]:
    """Names of the given videos, in one query; ``None`` entries are skipped."""
    ids = sorted({v for v in video_ids if v is not None})
    if not ids:
        return {}
    rows = session.execute(select(Video.id, Video.name).where(Video.id.in_(ids)))
    return {row.id: row.name for row in rows}


def file_counts(session: Session, video_ids: Iterable[int]) -> dict[int, int]:
    """How many files each video has, in one query; every requested ID is a key."""
    ids = sorted(set(video_ids))
    out = dict.fromkeys(ids, 0)
    if ids:
        for video_id, count in session.execute(
            select(File.video_id, func.count(File.id))
            .where(File.video_id.in_(ids))
            .group_by(File.video_id)
        ):
            if video_id is not None:
                out[video_id] = count
    return out


def files_to_watch(
    session: Session, video_ids: Iterable[int], preferred: Iterable[str], fallback: Iterable[str]
) -> dict[int, list[int]]:
    """Each video's files with a ``preferred`` assessment, or with a ``fallback`` one when it
    has none of those; files with any other assessment never. In ID order and in one query;
    every requested ID is a key."""
    ids = sorted(set(video_ids))
    first, second = set(preferred), set(fallback)
    chosen: dict[int, list[int]] = {v: [] for v in ids}
    spare: dict[int, list[int]] = {v: [] for v in ids}
    if ids:
        for video_id, file_id, assessment in session.execute(
            select(File.video_id, File.id, File.assessment)
            .where(File.video_id.in_(ids), File.assessment.in_(sorted(first | second)))
            .order_by(File.id)
        ):
            if video_id is None:
                continue
            (chosen if assessment in first else spare)[video_id].append(file_id)
    return {v: chosen[v] or spare[v] for v in ids}


def parent_ids_of(session: Session, file_id: int) -> list[int]:
    return list(
        session.scalars(
            select(FileParent.parent_file_id)
            .where(FileParent.child_file_id == file_id)
            .order_by(FileParent.parent_file_id)
        )
    )


def parent_ids_by_file(session: Session, file_ids: Iterable[int]) -> dict[int, list[int]]:
    """``parent_ids_of`` for several files in one query; every requested ID is a key."""
    ids = sorted(set(file_ids))
    out: dict[int, list[int]] = {i: [] for i in ids}
    if ids:
        for child, parent in session.execute(
            select(FileParent.child_file_id, FileParent.parent_file_id)
            .where(FileParent.child_file_id.in_(ids))
            .order_by(FileParent.child_file_id, FileParent.parent_file_id)
        ):
            out[child].append(parent)
    return out


def child_ids_of(session: Session, file_id: int) -> list[int]:
    return list(
        session.scalars(
            select(FileParent.child_file_id)
            .where(FileParent.parent_file_id == file_id)
            .order_by(FileParent.child_file_id)
        )
    )


def file_origins_of(session: Session, file_id: int) -> list[tuple[FileOrigin, Origin]]:
    rows = session.execute(
        select(FileOrigin, Origin)
        .join(Origin, Origin.id == FileOrigin.origin_id)
        .where(FileOrigin.file_id == file_id)
        .order_by(Origin.kind, Origin.value)
    )
    return list(rows)


def origin_filenames_of(session: Session, file_id: int) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    rows = session.execute(
        select(FileOriginFilename.origin_id, FileOriginFilename.filename)
        .where(FileOriginFilename.file_id == file_id)
        .order_by(FileOriginFilename.filename)
    )
    for origin_id, filename in rows:
        out.setdefault(origin_id, []).append(filename)
    return out


def components_of(session: Session, video_id: int) -> list[VideoComponent]:
    return list(
        session.scalars(
            select(VideoComponent)
            .where(VideoComponent.video_id == video_id)
            .order_by(VideoComponent.position, VideoComponent.id)
        )
    )


def rename_events_of(session: Session, file_id: int) -> list[RenameEvent]:
    return list(
        session.scalars(
            select(RenameEvent)
            .where(RenameEvent.file_id == file_id)
            .order_by(RenameEvent.completed_at, RenameEvent.event_id)
        )
    )


def get_or_create_origin(session: Session, kind: str, value: str) -> Origin:
    origin = session.scalars(
        select(Origin).where(Origin.kind == kind, Origin.value == value)
    ).one_or_none()
    if origin is None:
        origin = Origin(kind=kind, value=value)
        session.add(origin)
        session.flush()
    return origin


def find_origin(session: Session, kind: str, value: str) -> Origin | None:
    return session.scalars(
        select(Origin).where(Origin.kind == kind, Origin.value == value)
    ).one_or_none()
