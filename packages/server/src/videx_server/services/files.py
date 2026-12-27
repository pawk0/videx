"""File commands: manual create, metadata edit, filenames, assessment, detected-issue
dismissal, delete."""

from datetime import datetime
from typing import cast

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from videx_contracts.api.commands import (
    AssessmentResult,
    AssessmentSet,
    DeleteCommand,
    DeletedFileResult,
    DetectionDismissal,
    FileCreate,
    FileEdit,
    FilenamesAdd,
    FileResult,
    TechnicalPatch,
)
from videx_contracts.common import Assessment, PartialFingerprint
from videx_server.db.models import File, FileAddition, FileDetection, FileParent, RenameEvent, Video
from videx_server.errors import ApiError, conflict, invalid_state, not_found
from videx_server.services import graph
from videx_server.services import queries as q
from videx_server.services.context import bump
from videx_server.services.origins import (
    add_filename,
    attach_file_origin,
    has_manual_identity,
    insufficient_identity,
    link_names,
)
from videx_server.services.videos import delete_blocked


def _require_video(session: Session, video_id: int | None) -> None:
    if video_id is not None and session.get(Video, video_id) is None:
        raise invalid_state("video_id refers to a missing video.", {"video_id": video_id})


def _require_files(session: Session, ids: list[int]) -> None:
    for file_id in ids:
        if session.get(File, file_id) is None:
            raise invalid_state("A parent file does not exist.", {"file_id": file_id})


def fingerprint_exists(existing_id: int) -> ApiError:
    return conflict(
        "fingerprint_exists",
        "Another file record already has this complete fingerprint.",
        {"file_id": existing_id},
    )


def set_parents(session: Session, file: File, parent_ids: list[int]) -> bool:
    current = set(q.parent_ids_of(session, file.id))
    wanted = set(parent_ids)
    if current == wanted:
        return False
    if file.id in wanted:
        raise ApiError(409, "cycle_detected", "A file cannot be its own parent.", {})
    _require_files(session, sorted(wanted - current))
    session.execute(
        delete(FileParent).where(
            FileParent.child_file_id == file.id,
            FileParent.parent_file_id.in_(sorted(current - wanted)),
        )
    )
    for parent_id in sorted(wanted - current):
        session.add(FileParent(child_file_id=file.id, parent_file_id=parent_id))
    session.flush()
    return True


def create_file(session: Session, command: FileCreate, now: datetime) -> FileResult:
    fp = command.fingerprint
    complete = fp.complete()
    if complete is not None:
        existing = q.file_by_fingerprint(
            session, complete.hash_algorithm, complete.full_hash, complete.byte_size
        )
        if existing is not None:
            raise fingerprint_exists(existing.id)
    _require_video(session, command.video_id)
    graph.ensure_parent_limit(0, command.derivation_type, len(command.parent_file_ids))
    _require_files(session, command.parent_file_ids)
    tech = command.technical
    pv = tech.primary_video
    file = File(
        video_id=command.video_id,
        hash_algorithm=fp.hash_algorithm,
        full_hash=fp.full_hash,
        byte_size=fp.byte_size,
        assessment=command.assessment,
        derivation_type=command.derivation_type,
        notes=command.notes,
        flaws=command.flaws,
        duration_us=tech.duration_us,
        container=tech.container,
        video_codec=pv.video_codec,
        width=pv.width,
        height=pv.height,
        scan_type=pv.scan_type,
        bitrate_bps=tech.bitrate_bps,
        video_stream_bytes=tech.video_stream_bytes,
        revision=1,
    )
    session.add(file)
    session.flush()
    session.add(FileAddition(file_id=file.id, added_at=now))
    for name in command.filenames:
        add_filename(session, file.id, name)
    for origin in command.origins:
        attach_file_origin(session, file.id, origin, now)
        locator = q.get_or_create_origin(session, origin.kind, origin.value)
        link_names(session, file.id, locator.id, origin.filenames)
    set_parents(session, file, command.parent_file_ids)
    if not has_manual_identity(session, file):
        raise insufficient_identity(file.id)
    return FileResult(file_id=file.id, revision=file.revision)


def _apply_fingerprint(file: File, fp: PartialFingerprint) -> bool:
    """Replace a provisional file's partial fingerprint; report whether it changed."""
    current = (file.hash_algorithm, file.full_hash, file.byte_size)
    wanted = (fp.hash_algorithm, fp.full_hash, fp.byte_size)
    if wanted == current:
        return False
    if not file.is_provisional:
        raise invalid_state(
            "A complete fingerprint changes only through the correction action.",
            {"file_id": file.id},
        )
    if not fp.is_provisional:
        raise invalid_state(
            "Completing a fingerprint requires the confirmed completion workflow.",
            {"file_id": file.id},
        )
    file.hash_algorithm, file.full_hash, file.byte_size = wanted
    return True


def _apply_technical(file: File, patch: TechnicalPatch) -> bool:
    """Apply the technical metadata fields the patch sets; report whether any changed."""
    changed = False
    for name in ("duration_us", "container", "bitrate_bps"):
        if name in patch.model_fields_set and getattr(file, name) != getattr(patch, name):
            setattr(file, name, getattr(patch, name))
            changed = True
    if "primary_video" in patch.model_fields_set and patch.primary_video is not None:
        pv = patch.primary_video
        wanted = (pv.video_codec, pv.width, pv.height, pv.scan_type)
        if wanted != (file.video_codec, file.width, file.height, file.scan_type):
            file.video_codec, file.width, file.height, file.scan_type = wanted
            changed = True
    return changed


def edit_file(session: Session, file_id: int, command: FileEdit) -> FileResult:
    file = q.get_file(session, file_id)
    q.check_revision(file, command.expected_revision)
    fields = command.model_fields_set
    changed = False

    if "video_id" in fields and command.video_id != file.video_id:
        _require_video(session, command.video_id)
        file.video_id = command.video_id
        changed = True

    if "fingerprint" in fields and command.fingerprint is not None:
        changed = _apply_fingerprint(file, command.fingerprint) or changed
    if "technical" in fields and command.technical is not None:
        changed = _apply_technical(file, command.technical) or changed

    for name in ("notes", "flaws", "derivation_type"):
        if name in fields and getattr(file, name) != getattr(command, name):
            setattr(file, name, getattr(command, name))
            changed = True
    session.flush()

    parents = command.parent_file_ids if "parent_file_ids" in fields else None
    if parents is not None and set_parents(session, file, parents):
        changed = True
        graph.ensure_file_not_own_ancestor(session, file.id)
    graph.ensure_parent_limit(file.id, file.derivation_type, len(q.parent_ids_of(session, file.id)))
    if not has_manual_identity(session, file):
        raise insufficient_identity(file.id)
    if changed:
        bump(session, file)
    session.flush()
    return FileResult(file_id=file.id, revision=file.revision)


def add_filenames(session: Session, file_id: int, command: FilenamesAdd) -> FileResult:
    file = q.get_file(session, file_id)
    q.check_revision(file, command.expected_revision)
    changed = False
    for name in command.filenames:
        changed = add_filename(session, file.id, name) or changed
    if changed:
        bump(session, file)
    return FileResult(file_id=file.id, revision=file.revision)


def set_assessment(session: Session, file_id: int, command: AssessmentSet) -> AssessmentResult:
    file = q.get_file(session, file_id)
    q.check_revision(file, command.expected_revision)
    if file.assessment != command.assessment:
        file.assessment = command.assessment
        bump(session, file)
    session.flush()
    return AssessmentResult(
        file_id=file.id, revision=file.revision, assessment=cast(Assessment, file.assessment)
    )


def set_detection_dismissed(
    session: Session, file_id: int, command: DetectionDismissal
) -> FileResult:
    """Dismiss, or restore, one detected issue the file currently has."""
    file = q.get_file(session, file_id)
    q.check_revision(file, command.expected_revision)
    row = session.get(FileDetection, (file.id, command.code))
    if row is None:
        raise not_found("detection", command.code)
    if row.dismissed != command.dismissed:
        row.dismissed = command.dismissed
        bump(session, file)
    session.flush()
    return FileResult(file_id=file.id, revision=file.revision)


def delete_file(session: Session, file_id: int, command: DeleteCommand) -> DeletedFileResult:
    file = session.get(File, file_id)
    if file is None:
        raise not_found("file", file_id)
    q.check_revision(file, command.expected_revision)
    children = q.child_ids_of(session, file_id)
    if children:
        raise delete_blocked(
            [{"kind": "child_file", "id": c, "occurrence_id": None} for c in children]
        )
    session.execute(delete(FileParent).where(FileParent.child_file_id == file_id))
    session.execute(delete(RenameEvent).where(RenameEvent.file_id == file_id))
    session.flush()
    session.delete(file)
    session.flush()
    return DeletedFileResult(file_id=file_id, deleted=True)


def files_of_video(session: Session, video_id: int) -> list[File]:
    return list(session.scalars(select(File).where(File.video_id == video_id).order_by(File.id)))
