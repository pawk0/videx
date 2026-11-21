"""Origin associations on files and videos (docs/API.md section 5 "Origin associations").

Locators are shared and immutable; label, notes, and date belong to each association.
"""

from datetime import datetime
from typing import Literal

from pydantic import JsonValue
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from videx_contracts.api.commands import (
    FileOriginAttach,
    OriginCorrect,
    OriginEdit,
    OriginFilenames,
    OriginRemove,
    VideoOriginAttach,
)
from videx_contracts.common import OriginInput
from videx_server.db.models import (
    File,
    FileFilename,
    FileOrigin,
    FileOriginFilename,
    Origin,
    Video,
    VideoOrigin,
)
from videx_server.errors import ApiError, invalid_state, not_found
from videx_server.services import queries as q
from videx_server.services.context import bump

type OwnerKind = Literal["file", "video"]
type Association = FileOrigin | VideoOrigin


def details_conflict(
    origin: Origin, current: Association, incoming: OriginInput
) -> ApiError | None:
    conflicts: list[JsonValue] = []
    for field in ("label", "notes"):
        if field in incoming.model_fields_set:
            new = getattr(incoming, field)
            old = getattr(current, field)
            if new != old:
                conflicts.append(
                    {
                        "key": f"/origin_details/{field}",
                        "kind": origin.kind,
                        "value": origin.value,
                        "current": old,
                        "incoming": new,
                        "choices": ["current", "incoming", "value"],
                    }
                )
    if not conflicts:
        return None
    return ApiError(
        409,
        "origin_details_conflict",
        "The association already has different details; edit them explicitly.",
        {"origin_id": origin.id, "conflicts": conflicts},
    )


def _association(
    session: Session, owner: OwnerKind, owner_id: int, origin_id: int
) -> Association | None:
    if owner == "file":
        return session.get(FileOrigin, (owner_id, origin_id))
    return session.get(VideoOrigin, (owner_id, origin_id))


def _new_association(
    owner: OwnerKind,
    owner_id: int,
    origin_id: int,
    label: str | None,
    notes: str | None,
    now: datetime,
) -> Association:
    if owner == "file":
        return FileOrigin(
            file_id=owner_id, origin_id=origin_id, label=label, notes=notes, added_at=now
        )
    return VideoOrigin(
        video_id=owner_id, origin_id=origin_id, label=label, notes=notes, added_at=now
    )


def attach_video_origin(
    session: Session, video_id: int, origin: OriginInput, now: datetime
) -> bool:
    return _attach(session, "video", video_id, origin, now)


def attach_file_origin(session: Session, file_id: int, origin: OriginInput, now: datetime) -> bool:
    return _attach(session, "file", file_id, origin, now)


def _attach(
    session: Session, owner: OwnerKind, owner_id: int, origin: OriginInput, now: datetime
) -> bool:
    """Attach or reuse; returns whether anything changed. Conflicting details raise."""
    locator = q.get_or_create_origin(session, origin.kind, origin.value)
    existing = _association(session, owner, owner_id, locator.id)
    if existing is not None:
        problem = details_conflict(locator, existing, origin)
        if problem is not None:
            raise problem
        return False
    session.add(_new_association(owner, owner_id, locator.id, origin.label, origin.notes, now))
    session.flush()
    return True


def link_names(session: Session, file_id: int, origin_id: int, names: list[str]) -> bool:
    if not names:
        return False
    owned = set(q.filenames_of(session, file_id))
    missing = [n for n in names if n not in owned]
    if missing:
        raise invalid_state(
            "Filename links must refer to names already recorded for this file.",
            {"file_id": file_id, "filenames": list(missing)},
        )
    changed = False
    for name in names:
        if session.get(FileOriginFilename, (file_id, origin_id, name)) is None:
            session.add(FileOriginFilename(file_id=file_id, origin_id=origin_id, filename=name))
            changed = True
    session.flush()
    return changed


def add_filename(session: Session, file_id: int, name: str) -> bool:
    if session.get(FileFilename, (file_id, name)) is not None:
        return False
    session.add(FileFilename(file_id=file_id, filename=name))
    session.flush()
    return True


def has_manual_identity(session: Session, file: File) -> bool:
    if file.full_hash is not None:
        return True
    if session.scalars(
        select(FileFilename).where(FileFilename.file_id == file.id).limit(1)
    ).first():
        return True
    return (
        session.scalars(select(FileOrigin).where(FileOrigin.file_id == file.id).limit(1)).first()
        is not None
    )


def insufficient_identity(file_id: int) -> ApiError:
    return ApiError(
        409,
        "insufficient_file_identity",
        "A file needs at least a filename, an origin, or a full hash.",
        {"file_id": file_id},
    )


def _owner(
    session: Session, owner: OwnerKind, owner_id: int, expected_revision: int
) -> File | Video:
    record = q.get_file(session, owner_id) if owner == "file" else q.get_video(session, owner_id)
    q.check_revision(record, expected_revision)
    return record


def _result(owner: OwnerKind, record: File | Video, origin_id: int) -> JsonValue:
    return {
        "owner_kind": owner,
        "owner_id": record.id,
        "revision": record.revision,
        "origin_id": origin_id,
    }


def _require_association(
    session: Session, owner: OwnerKind, owner_id: int, origin_id: int
) -> Association:
    assoc = _association(session, owner, owner_id, origin_id)
    if assoc is None:
        raise not_found("origin_association", origin_id)
    return assoc


def attach(
    session: Session,
    owner: OwnerKind,
    owner_id: int,
    command: FileOriginAttach | VideoOriginAttach,
    now: datetime,
) -> JsonValue:
    record = _owner(session, owner, owner_id, command.expected_revision)
    changed = _attach(session, owner, owner_id, command.origin, now)
    locator = q.get_or_create_origin(session, command.origin.kind, command.origin.value)
    if isinstance(command, FileOriginAttach):
        changed = link_names(session, owner_id, locator.id, command.filenames) or changed
    if changed:
        bump(session, record)
    return _result(owner, record, locator.id)


def edit(
    session: Session, owner: OwnerKind, owner_id: int, origin_id: int, command: OriginEdit
) -> JsonValue:
    record = _owner(session, owner, owner_id, command.expected_revision)
    assoc = _require_association(session, owner, owner_id, origin_id)
    changed = False
    for field in ("label", "notes"):
        if field in command.model_fields_set:
            value = getattr(command, field)
            if getattr(assoc, field) != value:
                setattr(assoc, field, value)
                changed = True
    if changed:
        bump(session, record)
    session.flush()
    return _result(owner, record, origin_id)


def correct(
    session: Session,
    owner: OwnerKind,
    owner_id: int,
    origin_id: int,
    command: OriginCorrect,
    now: datetime,
) -> JsonValue:
    record = _owner(session, owner, owner_id, command.expected_revision)
    source = _require_association(session, owner, owner_id, origin_id)
    destination = q.get_or_create_origin(
        session, command.destination.kind, command.destination.value
    )
    if destination.id == origin_id:
        changed = (source.label, source.notes) != (command.label, command.notes)
        source.label, source.notes = command.label, command.notes
        if changed:
            bump(session, record)
        session.flush()
        return _result(owner, record, origin_id)

    target = _association(session, owner, owner_id, destination.id)
    names: list[str] = []
    if owner == "file":
        names = q.origin_filenames_of(session, owner_id).get(origin_id, [])
    if target is None:
        target = _new_association(
            owner, owner_id, destination.id, command.label, command.notes, source.added_at
        )
        session.add(target)
    else:
        target.label, target.notes = command.label, command.notes
        target.added_at = min(target.added_at, source.added_at)
    session.flush()
    if owner == "file":
        for name in names:
            if session.get(FileOriginFilename, (owner_id, destination.id, name)) is None:
                session.add(
                    FileOriginFilename(file_id=owner_id, origin_id=destination.id, filename=name)
                )
        session.execute(
            delete(FileOriginFilename).where(
                FileOriginFilename.file_id == owner_id, FileOriginFilename.origin_id == origin_id
            )
        )
    session.delete(source)
    session.flush()
    bump(session, record)
    return _result(owner, record, destination.id)


def remove(
    session: Session, owner: OwnerKind, owner_id: int, origin_id: int, command: OriginRemove
) -> JsonValue:
    record = _owner(session, owner, owner_id, command.expected_revision)
    assoc = _require_association(session, owner, owner_id, origin_id)
    if owner == "file":
        session.execute(
            delete(FileOriginFilename).where(
                FileOriginFilename.file_id == owner_id, FileOriginFilename.origin_id == origin_id
            )
        )
    session.delete(assoc)
    session.flush()
    if isinstance(record, File) and not has_manual_identity(session, record):
        raise insufficient_identity(record.id)
    bump(session, record)
    return _result(owner, record, origin_id)


def change_filenames(
    session: Session, file_id: int, origin_id: int, command: OriginFilenames
) -> JsonValue:
    record = _owner(session, "file", file_id, command.expected_revision)
    _require_association(session, "file", file_id, origin_id)
    changed = link_names(session, file_id, origin_id, command.add)
    for name in command.remove:
        link = session.get(FileOriginFilename, (file_id, origin_id, name))
        if link is not None:
            session.delete(link)
            changed = True
    session.flush()
    if changed:
        bump(session, record)
    return _result("file", record, origin_id)
