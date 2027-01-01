"""Small query helpers shared by services."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.orm import Session

from videx_contracts.api.resources import VideoReferenceKind
from videx_server.db.models import (
    File,
    FileAddition,
    FileFilename,
    FileOrigin,
    FileOriginFilename,
    FileParent,
    Origin,
    OriginWarning,
    RenameEvent,
    UnwantedVideo,
    Video,
    VideoComponent,
)
from videx_server.errors import not_found, revision_conflict

type FingerprintKey = tuple[str, str, int]  # Algorithm, full hash, byte size.

_FILES_BY_FINGERPRINT = "videx_files_by_fingerprint"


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


def full_hash_starts_with(prefix: str) -> ColumnElement[bool]:
    """Match a lowercase hex prefix as a range, which can use the index on ``full_hash``.

    ``startswith`` would become a ``LIKE``, which ignores case and so cannot use it.
    """
    return and_(File.full_hash >= prefix, File.full_hash < prefix + "g")


def video_name_contains(text: str) -> ColumnElement[bool]:
    """Match a video whose name contains ``text``, as every search for videos does."""
    return Video.name.contains(text, autoescape=True)


def filename_contains(text: str) -> ColumnElement[bool]:
    """Match an encountered filename that contains ``text``, as every search for files does."""
    return FileFilename.filename.contains(text, autoescape=True)


def file_by_fingerprint(session: Session, algorithm: str, full_hash: str, size: int) -> File | None:
    key = (algorithm, full_hash, size)
    known: dict[FingerprintKey, File] = session.info.get(_FILES_BY_FINGERPRINT, {})
    file = known.get(key)
    if file is not None and (file.hash_algorithm, file.full_hash, file.byte_size) == key:
        return file
    return session.scalars(
        select(File).where(
            File.hash_algorithm == algorithm, File.full_hash == full_hash, File.byte_size == size
        )
    ).one_or_none()


def prefetch_files_by_fingerprint(session: Session, keys: Iterable[FingerprintKey]) -> list[File]:
    """Load the files with these complete fingerprints, one query per hash algorithm.

    For the rest of the session ``file_by_fingerprint`` answers these from memory (a file
    found here is still checked against the fingerprint asked for; any other is queried)."""
    wanted = set(keys)
    by_algorithm: dict[str, set[str]] = {}
    for algorithm, full_hash, _ in wanted:
        by_algorithm.setdefault(algorithm, set()).add(full_hash)
    found: dict[FingerprintKey, File] = session.info.setdefault(_FILES_BY_FINGERPRINT, {})
    for algorithm, hashes in sorted(by_algorithm.items()):
        for file in session.scalars(
            select(File).where(File.hash_algorithm == algorithm, File.full_hash.in_(hashes))
        ):
            if file.full_hash is None or file.byte_size is None:
                continue  # A provisional record never matches a complete fingerprint.
            key = (algorithm, file.full_hash, file.byte_size)
            if key in wanted:
                found[key] = file
    return [found[key] for key in sorted(wanted) if key in found]


def filenames_of(session: Session, file_id: int) -> list[str]:
    return filenames_of_many(session, [file_id])[file_id]


def filenames_of_many(session: Session, file_ids: Sequence[int]) -> dict[int, list[str]]:
    """Each file's encountered names, sorted, in one query; every requested ID is a key."""
    out: dict[int, list[str]] = {file_id: [] for file_id in file_ids}
    if out:
        for file_id, name in session.execute(
            select(FileFilename.file_id, FileFilename.filename)
            .where(FileFilename.file_id.in_(out))
            .order_by(FileFilename.file_id, FileFilename.filename)
        ):
            out[file_id].append(name)
    return out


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


def additions_of_files(session: Session, file_ids: Iterable[int]) -> dict[int, FileAddition]:
    """When each file was added to the catalog; files without a known date are left out."""
    rows = session.scalars(select(FileAddition).where(FileAddition.file_id.in_(set(file_ids))))
    return {row.file_id: row for row in rows}


@dataclass(frozen=True, slots=True)
class FlaggedOrigin:
    """An origin of a file that carries a warning, with that file's label for it."""

    origin_id: int
    kind: str
    value: str
    label: str | None
    warning: str

    @property
    def name(self) -> str:
        """How to name the origin briefly: a website by its name, a link by its label."""
        return self.value if self.kind == "website" else self.label or self.value


def origin_warnings_of_files(
    session: Session, file_ids: Iterable[int]
) -> dict[int, list[FlaggedOrigin]]:
    """The warned origins of each file, in one query, oldest association first.

    Every requested ID is a key; a file without warned origins maps to ``[]``.
    """
    ids = sorted(set(file_ids))
    out: dict[int, list[FlaggedOrigin]] = {i: [] for i in ids}
    if ids:
        rows = session.execute(
            select(
                FileOrigin.file_id,
                Origin.id,
                Origin.kind,
                Origin.value,
                FileOrigin.label,
                OriginWarning.warning,
            )
            .join(Origin, Origin.id == FileOrigin.origin_id)
            .join(OriginWarning, OriginWarning.origin_id == Origin.id)
            .where(FileOrigin.file_id.in_(ids))
            .order_by(FileOrigin.file_id, FileOrigin.added_at, Origin.id)
        )
        for file_id, origin_id, kind, value, label, warning in rows:
            out[file_id].append(FlaggedOrigin(origin_id, kind, value, label, warning))
    return out


def video_names(session: Session, video_ids: Iterable[int | None]) -> dict[int, str]:
    """Names of the given videos, in one query; ``None`` entries are skipped."""
    ids = sorted({v for v in video_ids if v is not None})
    if not ids:
        return {}
    rows = session.execute(select(Video.id, Video.name).where(Video.id.in_(ids)))
    return {row.id: row.name for row in rows}


def not_wanted_videos(session: Session, video_ids: Iterable[int]) -> set[int]:
    """Which of the given videos are marked as not wanted, in one query."""
    ids = sorted(set(video_ids))
    if not ids:
        return set()
    return set(
        session.scalars(select(UnwantedVideo.video_id).where(UnwantedVideo.video_id.in_(ids)))
    )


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


def files_with_assessments(
    session: Session, video_ids: Iterable[int], assessments: Iterable[str]
) -> dict[int, list[tuple[int, str, int]]]:
    """Each video's files with one of ``assessments``, as (ID, assessment, revision), in ID
    order and in one query; every requested ID is a key."""
    ids = sorted(set(video_ids))
    out: dict[int, list[tuple[int, str, int]]] = {v: [] for v in ids}
    if ids:
        for video_id, file_id, assessment, revision in session.execute(
            select(File.video_id, File.id, File.assessment, File.revision)
            .where(File.video_id.in_(ids), File.assessment.in_(sorted(set(assessments))))
            .order_by(File.id)
        ):
            if video_id is not None:
                out[video_id].append((file_id, assessment, revision))
    return out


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
    return file_origins_of_many(session, [file_id])[file_id]


def file_origins_of_many(
    session: Session, file_ids: Sequence[int]
) -> dict[int, list[tuple[FileOrigin, Origin]]]:
    """Each file's origin associations, by origin kind and value, in one query."""
    out: dict[int, list[tuple[FileOrigin, Origin]]] = {file_id: [] for file_id in file_ids}
    if out:
        for assoc, origin in session.execute(
            select(FileOrigin, Origin)
            .join(Origin, Origin.id == FileOrigin.origin_id)
            .where(FileOrigin.file_id.in_(out))
            .order_by(FileOrigin.file_id, Origin.kind, Origin.value)
        ):
            out[assoc.file_id].append((assoc, origin))
    return out


def origin_filenames_of(session: Session, file_id: int) -> dict[int, list[str]]:
    return origin_filenames_of_many(session, [file_id])[file_id]


def origin_filenames_of_many(
    session: Session, file_ids: Sequence[int]
) -> dict[int, dict[int, list[str]]]:
    """Each file's filenames per origin ID, sorted, in one query."""
    out: dict[int, dict[int, list[str]]] = {file_id: {} for file_id in file_ids}
    if out:
        for file_id, origin_id, filename in session.execute(
            select(
                FileOriginFilename.file_id,
                FileOriginFilename.origin_id,
                FileOriginFilename.filename,
            )
            .where(FileOriginFilename.file_id.in_(out))
            .order_by(FileOriginFilename.file_id, FileOriginFilename.filename)
        ):
            out[file_id].setdefault(origin_id, []).append(filename)
    return out


def components_of(session: Session, video_id: int) -> list[VideoComponent]:
    return list(
        session.scalars(
            select(VideoComponent)
            .where(VideoComponent.video_id == video_id)
            .order_by(VideoComponent.position, VideoComponent.id)
        )
    )


class Reference(NamedTuple):
    """A record that refers to a video; only component references have an occurrence ID."""

    kind: VideoReferenceKind
    owner_id: int
    occurrence_id: int | None


def references_to_video(session: Session, video_id: int) -> list[Reference]:
    """What refers to a video: its files, then its clips, then the videos it is a component of,
    each in ID order."""
    files = session.scalars(select(File.id).where(File.video_id == video_id).order_by(File.id))
    clips = session.scalars(
        select(Video.id).where(Video.source_video_id == video_id).order_by(Video.id)
    )
    components = session.execute(
        select(VideoComponent.video_id, VideoComponent.id)
        .where(VideoComponent.component_video_id == video_id)
        .order_by(VideoComponent.video_id, VideoComponent.id)
    )
    return [
        *(Reference("assigned_file", file_id, None) for file_id in files),
        *(Reference("clip_source", clip_id, None) for clip_id in clips),
        *(Reference("component", owner_id, occurrence) for owner_id, occurrence in components),
    ]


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
