"""Commands that change several records at once, in one transaction.

The browser catalog submits these today; they reuse the single-record file and video services,
so every rule (revisions, video existence, relationship safeguards) applies to each record.
"""

from typing import Annotated, Literal

from pydantic import Field, JsonValue
from sqlalchemy.orm import Session

from videx_contracts.api import commands as c
from videx_contracts.common import Assessment, Contract, Id, NonBlank, Revision
from videx_server.errors import invalid_state
from videx_server.services import files, videos
from videx_server.services import queries as q

ASSIGN_NEW_VIDEO_KIND = "web.file.assign_new_video.v1"
FILES_BULK_KIND = "web.files.bulk.v1"
KEEP_ONE_KIND = "web.video.keep_one.v1"

MAX_BULK_FILES = 500


class AssignNewVideo(c.RevisionedMutation):
    """Create a video and assign one file to it."""

    name: NonBlank


class BulkFile(Contract):
    file_id: Id
    expected_revision: Revision


class BulkFiles(c.Mutation):
    """One change applied to several files."""

    action: Literal["assign", "assign_new", "assess"]
    files: Annotated[list[BulkFile], Field(min_length=1, max_length=MAX_BULK_FILES)]
    video_id: Id | None = None
    name: NonBlank | None = None
    assessment: Assessment | None = None


class KeepOne(c.Mutation):
    """Keep one unreviewed file of a video and reject the others."""

    keep: BulkFile
    reject: Annotated[list[BulkFile], Field(min_length=1, max_length=MAX_BULK_FILES)]


def _create_video(session: Session, operation_id: str, name: str) -> int:
    created = videos.create_video(session, c.VideoCreate(operation_id=operation_id, name=name))
    assert isinstance(created, dict)
    video_id = created["video_id"]
    assert isinstance(video_id, int)
    return video_id


def _assign(
    session: Session, operation_id: str, file_id: int, revision: int, video_id: int | None
) -> None:
    files.edit_file(
        session,
        file_id,
        c.FileEdit(operation_id=operation_id, expected_revision=revision, video_id=video_id),
    )


def _assess(
    session: Session, operation_id: str, file_id: int, revision: int, assessment: Assessment
) -> None:
    files.set_assessment(
        session,
        file_id,
        c.AssessmentSet(
            operation_id=operation_id, expected_revision=revision, assessment=assessment
        ),
    )


def assign_new_video(session: Session, file_id: int, command: AssignNewVideo) -> JsonValue:
    video_id = _create_video(session, command.operation_id, command.name)
    _assign(session, command.operation_id, file_id, command.expected_revision, video_id)
    return {"video_id": video_id, "file_id": file_id}


def change_files(session: Session, command: BulkFiles) -> JsonValue:
    video_id = command.video_id
    match command.action:
        case "assign":
            if video_id is None:
                raise invalid_state("Choose the video to assign.")
        case "assign_new":
            if command.name is None:
                raise invalid_state("Name the new video.")
            video_id = _create_video(session, command.operation_id, command.name)
        case "assess":
            if command.assessment is None:
                raise invalid_state("Choose the assessment to set.")
    for item in command.files:
        if command.action == "assess":
            assert command.assessment is not None
            _assess(
                session,
                command.operation_id,
                item.file_id,
                item.expected_revision,
                command.assessment,
            )
        else:
            _assign(session, command.operation_id, item.file_id, item.expected_revision, video_id)
    return {"file_ids": [item.file_id for item in command.files], "video_id": video_id}


def keep_one(session: Session, video_id: int, command: KeepOne) -> JsonValue:
    """Every listed file must still be an unreviewed file of the video, or nothing changes."""
    decisions: list[tuple[BulkFile, Assessment]] = [
        (command.keep, "kept"),
        *((item, "rejected") for item in command.reject if item.file_id != command.keep.file_id),
    ]
    for item, assessment in decisions:
        file = q.get_file(session, item.file_id)
        if file.video_id != video_id or file.assessment != "unreviewed":
            raise invalid_state(
                f"File #{file.id} is no longer an unreviewed file of this video.",
                {"file_id": file.id},
            )
        _assess(session, command.operation_id, item.file_id, item.expected_revision, assessment)
    return {
        "kept_file_id": command.keep.file_id,
        "rejected_file_ids": [item.file_id for item, _ in decisions[1:]],
    }
