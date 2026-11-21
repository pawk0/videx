"""Small query helpers shared by services."""

from sqlalchemy import select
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
    VideoOrigin,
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


def parent_ids_of(session: Session, file_id: int) -> list[int]:
    return list(
        session.scalars(
            select(FileParent.parent_file_id)
            .where(FileParent.child_file_id == file_id)
            .order_by(FileParent.parent_file_id)
        )
    )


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


def video_origins_of(session: Session, video_id: int) -> list[tuple[VideoOrigin, Origin]]:
    rows = session.execute(
        select(VideoOrigin, Origin)
        .join(Origin, Origin.id == VideoOrigin.origin_id)
        .where(VideoOrigin.video_id == video_id)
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
