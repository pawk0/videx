"""Origin associations on files (docs/API.md section 5 "Origin associations"), and the
warnings set on origins themselves (docs/DESIGN.md "Origin warnings").

Locators are shared and immutable; label, notes, and date belong to each association. A
warning belongs to the locator, so it is shown with every file from that origin.
"""

from datetime import datetime

from pydantic import JsonValue
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from videx_contracts.api import commands as c
from videx_contracts.api.commands import (
    FileOriginAttach,
    OriginCorrect,
    OriginEdit,
    OriginFilenames,
    OriginRemove,
    OriginResult,
)
from videx_contracts.common import Contract, Id, OriginInput, Text
from videx_server.db.models import (
    File,
    FileFilename,
    FileOrigin,
    FileOriginFilename,
    Origin,
    OriginWarning,
)
from videx_server.errors import ApiError, conflict, invalid_state, not_found
from videx_server.services import queries as q
from videx_server.services.context import bump


def details_conflict(origin: Origin, current: FileOrigin, incoming: OriginInput) -> ApiError | None:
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


def attach_file_origin(session: Session, file_id: int, origin: OriginInput, now: datetime) -> bool:
    """Attach or reuse; returns whether anything changed. Conflicting details raise."""
    locator = q.get_or_create_origin(session, origin.kind, origin.value)
    existing = session.get(FileOrigin, (file_id, locator.id))
    if existing is not None:
        problem = details_conflict(locator, existing, origin)
        if problem is not None:
            raise problem
        return False
    session.add(
        FileOrigin(
            file_id=file_id,
            origin_id=locator.id,
            label=origin.label,
            notes=origin.notes,
            added_at=now,
        )
    )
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


def _file(session: Session, file_id: int, expected_revision: int) -> File:
    record = q.get_file(session, file_id)
    q.check_revision(record, expected_revision)
    return record


def _result(record: File, origin_id: int) -> OriginResult:
    return OriginResult(file_id=record.id, revision=record.revision, origin_id=origin_id)


def _require_association(session: Session, file_id: int, origin_id: int) -> FileOrigin:
    assoc = session.get(FileOrigin, (file_id, origin_id))
    if assoc is None:
        raise not_found("origin_association", origin_id)
    return assoc


def attach(
    session: Session, file_id: int, command: FileOriginAttach, now: datetime
) -> OriginResult:
    record = _file(session, file_id, command.expected_revision)
    changed = attach_file_origin(session, file_id, command.origin, now)
    locator = q.get_or_create_origin(session, command.origin.kind, command.origin.value)
    changed = link_names(session, file_id, locator.id, command.filenames) or changed
    if changed:
        bump(session, record)
    return _result(record, locator.id)


def edit(session: Session, file_id: int, origin_id: int, command: OriginEdit) -> OriginResult:
    record = _file(session, file_id, command.expected_revision)
    assoc = _require_association(session, file_id, origin_id)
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
    return _result(record, origin_id)


def correct(session: Session, file_id: int, origin_id: int, command: OriginCorrect) -> OriginResult:
    record = _file(session, file_id, command.expected_revision)
    source = _require_association(session, file_id, origin_id)
    destination = q.get_or_create_origin(
        session, command.destination.kind, command.destination.value
    )
    if destination.id == origin_id:
        changed = (source.label, source.notes) != (command.label, command.notes)
        source.label, source.notes = command.label, command.notes
        if changed:
            bump(session, record)
        session.flush()
        return _result(record, origin_id)

    target = session.get(FileOrigin, (file_id, destination.id))
    names = q.origin_filenames_of(session, file_id).get(origin_id, [])
    if target is None:
        session.add(
            FileOrigin(
                file_id=file_id,
                origin_id=destination.id,
                label=command.label,
                notes=command.notes,
                added_at=source.added_at,
            )
        )
    else:
        target.label, target.notes = command.label, command.notes
        target.added_at = min(target.added_at, source.added_at)
    session.flush()
    for name in names:
        if session.get(FileOriginFilename, (file_id, destination.id, name)) is None:
            session.add(
                FileOriginFilename(file_id=file_id, origin_id=destination.id, filename=name)
            )
    session.execute(
        delete(FileOriginFilename).where(
            FileOriginFilename.file_id == file_id, FileOriginFilename.origin_id == origin_id
        )
    )
    session.delete(source)
    session.flush()
    bump(session, record)
    return _result(record, destination.id)


def remove(session: Session, file_id: int, origin_id: int, command: OriginRemove) -> OriginResult:
    record = _file(session, file_id, command.expected_revision)
    assoc = _require_association(session, file_id, origin_id)
    session.execute(
        delete(FileOriginFilename).where(
            FileOriginFilename.file_id == file_id, FileOriginFilename.origin_id == origin_id
        )
    )
    session.delete(assoc)
    session.flush()
    if not has_manual_identity(session, record):
        raise insufficient_identity(record.id)
    bump(session, record)
    return _result(record, origin_id)


def change_filenames(
    session: Session, file_id: int, origin_id: int, command: OriginFilenames
) -> OriginResult:
    record = _file(session, file_id, command.expected_revision)
    _require_association(session, file_id, origin_id)
    changed = link_names(session, file_id, origin_id, command.add)
    for name in command.remove:
        link = session.get(FileOriginFilename, (file_id, origin_id, name))
        if link is not None:
            session.delete(link)
            changed = True
    session.flush()
    if changed:
        bump(session, record)
    return _result(record, origin_id)


# ---------------------------------------------------------------- origin warnings


class OriginWarningEdit(c.Mutation):
    """Set, change, or clear (``None`` or blank) the warning on one origin.

    ``expected`` is the warning as the page showed it, so a change made meanwhile from another
    page is not overwritten unseen. Origins carry no revision of their own."""

    warning: Text | None
    expected: Text | None


class OriginWarningResult(Contract):
    origin_id: Id
    warning: str | None


def _cleaned(text: str | None) -> str | None:
    """Surrounding whitespace dropped; a blank warning is no warning."""
    return (text or "").strip() or None


def set_warning(
    session: Session, origin_id: int, command: OriginWarningEdit, now: datetime
) -> OriginWarningResult:
    if session.get(Origin, origin_id) is None:
        raise not_found("origin", origin_id)
    current = session.get(OriginWarning, origin_id)
    shown = None if current is None else current.warning
    if _cleaned(command.expected) != shown:
        raise conflict(
            "origin_warning_conflict",
            "The origin's warning changed after it was loaded.",
            {"origin_id": origin_id, "current": shown},
        )
    wanted = _cleaned(command.warning)
    if wanted is None:
        if current is not None:
            session.delete(current)
    elif current is None:
        session.add(OriginWarning(origin_id=origin_id, warning=wanted, updated_at=now))
    elif current.warning != wanted:
        current.warning, current.updated_at = wanted, now
    session.flush()
    return OriginWarningResult(origin_id=origin_id, warning=wanted)
