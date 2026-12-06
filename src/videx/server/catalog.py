"""Catalog rules: collecting files, renames, edits, relationships and deletion.

Functions take an open session inside a write transaction and raise ``RefusedError`` when a rule
blocks the change; the caller's transaction then rolls back, so nothing is half done.
"""

from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from videx.server.db import (
    Clip,
    Component,
    Derivation,
    File,
    Filename,
    Origin,
    Parent,
    RenameEvent,
    Video,
)
from videx.server.naming import Facts, propose
from videx.tags import PREFIX_LENGTH
from videx.wire import (
    Assessment,
    Collected,
    CollectItem,
    CollectRequest,
    FileInfo,
    Fingerprint,
    RenameBlocked,
    RenamePlan,
    RenameReport,
    Technical,
)

ACCEPTED: tuple[Assessment, ...] = ("kept", "needs_upgrade")
SINGLE_PARENT: tuple[Derivation, ...] = ("reencode", "remux", "clip_extraction")


class RefusedError(Exception):
    """A catalog rule blocks the change; the message says why, for the person who asked."""


class MissingError(RefusedError):
    """The record does not exist (any more)."""


def get_video(session: Session, video_id: int) -> Video:
    if (video := session.get(Video, video_id)) is None:
        raise MissingError(f"There is no video v{video_id}.")
    return video


def get_file(session: Session, file_id: int) -> File:
    if (file := session.get(File, file_id)) is None:
        raise MissingError(f"There is no file #{file_id}.")
    return file


def by_fingerprint(session: Session, fingerprint: Fingerprint) -> File | None:
    query = select(File).where(
        File.full_hash == fingerprint.full_hash, File.byte_size == fingerprint.byte_size
    )
    return session.scalars(query).first()


def add_name(session: Session, file_id: int, filename: str) -> None:
    session.execute(
        insert(Filename).values(file_id=file_id, filename=filename).on_conflict_do_nothing()
    )


def add_origin(session: Session, file_id: int, origin: str) -> None:
    if origin := origin.strip():
        session.execute(
            insert(Origin).values(file_id=file_id, origin=origin).on_conflict_do_nothing()
        )


def remove_origin(session: Session, file_id: int, origin: str) -> None:
    session.execute(delete(Origin).where(Origin.file_id == file_id, Origin.origin == origin))


# ---------------------------------------------------------------- collecting


def collect(session: Session, request: CollectRequest) -> list[Collected]:
    return [_collect(session, item, request.origin) for item in request.items]


def _collect(session: Session, item: CollectItem, origin: str | None) -> Collected:
    file = by_fingerprint(session, item.fingerprint)
    created = file is None
    if file is None:
        fp = item.fingerprint
        file = File(full_hash=fp.full_hash, byte_size=fp.byte_size, assessment="unreviewed")
        session.add(file)
        session.flush()
    warnings = fill_technical(file, item.technical)
    add_name(session, file.id, item.filename)
    if origin is not None:
        add_origin(session, file.id, origin)
    return Collected(
        file_id=file.id,
        created=created,
        video_id=file.video_id,
        assessment=file.assessment,
        warnings=warnings,
    )


def _keep[T](old: T | None, new: T | None, label: str, warnings: list[str]) -> T | None:
    if old is not None and new is not None and old != new:
        warnings.append(f"The catalog keeps {label} {old}; this copy has {new}.")
    return new if old is None else old


def fill_technical(file: File, new: Technical) -> list[str]:
    """Fill unknown values; a known one is never overwritten, only reported. Codec, size and
    scan type describe one stream, so none is filled while any of them disagrees."""
    warnings: list[str] = []
    file.duration_us = _keep(file.duration_us, new.duration_us, "duration (µs)", warnings)
    file.container = _keep(file.container, new.container, "container", warnings)
    file.bitrate_bps = _keep(file.bitrate_bps, new.bitrate_bps, "bitrate", warnings)
    mine = (file.video_codec, file.width, file.height, file.scan_type)
    theirs = (new.video_codec, new.width, new.height, new.scan_type)
    if any(a is not None and b is not None and a != b for a, b in zip(mine, theirs, strict=True)):
        warnings.append(f"The catalog keeps video stream {mine}; this copy has {theirs}.")
        return warnings
    file.video_codec = file.video_codec or new.video_codec
    file.scan_type = file.scan_type or new.scan_type
    if file.width is None:
        file.width, file.height = new.width, new.height
    return warnings


# ---------------------------------------------------------------- renames


def prefix_length(session: Session, full_hash: str) -> int:
    """The shortest hash prefix, at least 8 long, that no other file in the catalog shares."""
    others = session.scalars(
        select(File.full_hash).where(
            File.full_hash.startswith(full_hash[:PREFIX_LENGTH]), File.full_hash != full_hash
        )
    )
    shared = 0
    for other in others:
        if other is not None:
            while shared < len(full_hash) and other[: shared + 1] == full_hash[: shared + 1]:
                shared += 1
    return max(PREFIX_LENGTH, shared + 1)


def rename_plan(session: Session, fingerprint: Fingerprint, filename: str) -> RenamePlan:
    file = by_fingerprint(session, fingerprint)
    if file is None or file.full_hash is None:
        return RenameBlocked(reasons=["The catalog does not know this file; collect it first."])
    if file.video_id is None:
        return RenameBlocked(reasons=["Assign the file to a video first."])
    video = get_video(session, file.video_id)
    facts = Facts(
        video_id=video.id,
        full_hash=file.full_hash,
        prefix_length=prefix_length(session, file.full_hash),
        width=file.width,
        height=file.height,
        scan_type=file.scan_type,
        video_codec=file.video_codec,
        clip_classification=video.clip_classification,
    )
    return propose(filename, facts)


def report_rename(session: Session, report: RenameReport) -> None:
    """Record a rename done on disk; sending the same event again changes nothing."""
    file = by_fingerprint(session, report.fingerprint)
    if file is None:
        raise MissingError("The catalog does not know the renamed file.")
    if session.get(RenameEvent, report.event_id) is not None:
        return
    session.add(
        RenameEvent(
            event_id=report.event_id,
            file_id=file.id,
            previous_filename=report.previous_filename,
            new_filename=report.new_filename,
            completed_at=to_micros(report.completed_at),
        )
    )
    add_name(session, file.id, report.previous_filename)
    add_name(session, file.id, report.new_filename)


def to_micros(moment: datetime) -> int:
    delta = moment.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def names_of(session: Session, file_id: int) -> list[str]:
    query = select(Filename.filename).where(Filename.file_id == file_id).order_by(Filename.filename)
    return list(session.scalars(query))


def origins_of(session: Session, file_id: int) -> list[str]:
    query = select(Origin.origin).where(Origin.file_id == file_id).order_by(Origin.origin)
    return list(session.scalars(query))


def history(session: Session, file_id: int) -> list[RenameEvent]:
    query = select(RenameEvent).where(RenameEvent.file_id == file_id)
    return list(session.scalars(query.order_by(RenameEvent.completed_at, RenameEvent.event_id)))


def file_infos(session: Session, ids: Iterable[int]) -> list[FileInfo]:
    """What the collector needs to find and restore files; unknown ids are left out."""
    infos: list[FileInfo] = []
    for file in session.scalars(select(File).where(File.id.in_(list(ids))).order_by(File.id)):
        restorable = dict.fromkeys(e.previous_filename for e in history(session, file.id))
        infos.append(
            FileInfo(
                id=file.id,
                video_id=file.video_id,
                assessment=file.assessment,
                full_hash=file.full_hash,
                byte_size=file.byte_size,
                filenames=names_of(session, file.id),
                restorable=list(restorable),
            )
        )
    return infos


# ---------------------------------------------------------------- relationships


def reaches(edges: dict[int, set[int]], starts: Iterable[int], goal: int) -> bool:
    seen: set[int] = set()
    stack = list(starts)
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node not in seen:
            seen.add(node)
            stack.extend(edges.get(node, ()))
    return False


def video_edges(session: Session) -> dict[int, set[int]]:
    """Combined video → component and clip → source, as one graph that must stay acyclic."""
    edges: dict[int, set[int]] = {}
    for video_id, source in session.execute(select(Video.id, Video.source_video_id)):
        if source is not None:
            edges.setdefault(video_id, set()).add(source)
    for video_id, component in session.execute(
        select(Component.video_id, Component.component_video_id)
    ):
        edges.setdefault(video_id, set()).add(component)
    return edges


def check_video_links(session: Session, video: Video, targets: set[int]) -> None:
    """Refuse when ``video`` linking to ``targets`` (its source and components) makes a cycle."""
    for target in targets:
        get_video(session, target)
    edges = video_edges(session)
    edges[video.id] = targets
    if reaches(edges, targets, video.id):
        raise RefusedError("That would make a video part or source of itself.")


def set_parents(
    session: Session, file: File, derivation: Derivation | None, parents: set[int]
) -> None:
    if parents and derivation is None:
        raise RefusedError("Choose how the file was derived before naming its parents.")
    if derivation in SINGLE_PARENT and len(parents) > 1:
        raise RefusedError(f"A {derivation} has at most one known parent.")
    edges: dict[int, set[int]] = {}
    for child, parent in session.execute(select(Parent.child_file_id, Parent.parent_file_id)):
        edges.setdefault(child, set()).add(parent)
    for parent in parents:
        get_file(session, parent)
    if reaches(edges, parents, file.id):
        raise RefusedError("That would make a file its own ancestor.")
    file.derivation_type = derivation
    session.execute(delete(Parent).where(Parent.child_file_id == file.id))
    session.add_all(Parent(child_file_id=file.id, parent_file_id=p) for p in sorted(parents))


def parent_ids(session: Session, file_id: int) -> list[int]:
    query = select(Parent.parent_file_id).where(Parent.child_file_id == file_id)
    return list(session.scalars(query.order_by(Parent.parent_file_id)))


def child_ids(session: Session, file_id: int) -> list[int]:
    query = select(Parent.child_file_id).where(Parent.parent_file_id == file_id)
    return list(session.scalars(query.order_by(Parent.child_file_id)))


def set_components(session: Session, video: Video, entries: list[tuple[int, str | None]]) -> None:
    """Replace the ordered component list; the same video may appear more than once."""
    targets = {component for component, _ in entries}
    if video.source_video_id is not None:
        targets.add(video.source_video_id)
    check_video_links(session, video, targets)
    session.execute(delete(Component).where(Component.video_id == video.id))
    session.add_all(
        Component(video_id=video.id, position=i, component_video_id=c, notes=n)
        for i, (c, n) in enumerate(entries)
    )


def components_of(session: Session, video_id: int) -> list[Component]:
    query = select(Component).where(Component.video_id == video_id)
    return list(session.scalars(query.order_by(Component.position)))


def set_source(session: Session, video: Video, clip: Clip, source: int | None) -> None:
    if source is not None and clip != "clip":
        raise RefusedError("Only a clip can have a source video.")
    targets = {c.component_video_id for c in components_of(session, video.id)}
    check_video_links(session, video, targets | ({source} if source else set()))
    video.clip_classification, video.source_video_id = clip, source


# ---------------------------------------------------------------- deletion


def delete_video(session: Session, video: Video) -> None:
    files = select(File.id).where(File.video_id == video.id)
    clips = select(Video.id).where(Video.source_video_id == video.id)
    users = select(Component.video_id).where(Component.component_video_id == video.id)
    uses = [
        *(f"file #{i}" for i in session.scalars(files)),
        *(f"clip v{i}" for i in session.scalars(clips)),
        *(f"v{i}" for i in session.scalars(users)),
    ]
    if uses:
        raise RefusedError(f"v{video.id} is still used by {', '.join(uses)}.")
    session.execute(delete(Video).where(Video.id == video.id))


def delete_file(session: Session, file: File) -> None:
    if children := child_ids(session, file.id):
        raise RefusedError(f"#{file.id} is a parent of {', '.join(f'#{c}' for c in children)}.")
    session.execute(delete(Parent).where(Parent.child_file_id == file.id))
    session.execute(delete(File).where(File.id == file.id))


def search_videos(session: Session, text: str, limit: int = 20) -> list[Video]:
    query = select(Video).where(or_(Video.name.icontains(text), Video.id == _number(text)))
    return list(session.scalars(query.order_by(Video.id).limit(limit)))


def _number(text: str) -> int:
    digits = text.strip().lstrip("v#")
    return int(digits) if digits.isdigit() else 0
