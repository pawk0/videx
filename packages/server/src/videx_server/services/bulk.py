"""Commands that change several records at once, in one transaction.

The browser catalog submits these today; they reuse the single-record file and video services,
so every rule (revisions, video existence, relationship safeguards) applies to each record.
"""

from typing import Annotated, Literal

from pydantic import Field, model_validator
from sqlalchemy.orm import Session

from videx_contracts.api import commands as c
from videx_contracts.common import Assessment, Contract, Id, NonBlank, Revision
from videx_server.errors import invalid_state
from videx_server.services import files, videos
from videx_server.services import queries as q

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


class AssignAndDecide(c.RevisionedMutation):
    """Assign one file to a video and record its assessment, rejecting any listed unreviewed
    files of that video, while identifying it (the decision made after watching it beside the
    video's files)."""

    video_id: Id
    assessment: Literal["kept", "rejected"]
    reject: Annotated[list[BulkFile], Field(default_factory=list, max_length=MAX_BULK_FILES)]

    @model_validator(mode="after")
    def _valid(self) -> AssignAndDecide:
        if self.reject and self.assessment != "kept":
            raise ValueError("other files are rejected only when this one is kept")
        return self


class KeepOne(c.Mutation):
    """Keep one unreviewed file of a video and reject the others."""

    keep: BulkFile
    reject: Annotated[list[BulkFile], Field(min_length=1, max_length=MAX_BULK_FILES)]


class AssignNewVideoResult(Contract):
    video_id: Id
    file_id: Id


class BulkFilesResult(Contract):
    file_ids: list[Id]
    video_id: Id | None  # The video assigned or created; None when assessing.


class AssignAndDecideResult(Contract):
    file_id: Id
    video_id: Id
    assessment: Assessment
    rejected_file_ids: list[Id]


class KeepOneResult(Contract):
    kept_file_id: Id
    rejected_file_ids: list[Id]


def _create_video(session: Session, operation_id: str, name: str) -> int:
    command = c.VideoCreate(operation_id=operation_id, name=name)
    return videos.create_video(session, command).video_id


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


def assign_new_video(
    session: Session, file_id: int, command: AssignNewVideo
) -> AssignNewVideoResult:
    video_id = _create_video(session, command.operation_id, command.name)
    _assign(session, command.operation_id, file_id, command.expected_revision, video_id)
    return AssignNewVideoResult(video_id=video_id, file_id=file_id)


def change_files(session: Session, command: BulkFiles) -> BulkFilesResult:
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
    return BulkFilesResult(file_ids=[item.file_id for item in command.files], video_id=video_id)


def _require_unreviewed_of(session: Session, video_id: int, file_id: int) -> None:
    file = q.get_file(session, file_id)
    if file.video_id != video_id or file.assessment != "unreviewed":
        raise invalid_state(
            f"File #{file.id} is no longer an unreviewed file of this video.",
            {"file_id": file.id},
        )


def assign_and_decide(
    session: Session, file_id: int, command: AssignAndDecide
) -> AssignAndDecideResult:
    """Every file to reject must still be an unreviewed file of the video, or nothing changes."""
    rejects = [item for item in command.reject if item.file_id != file_id]
    for item in rejects:
        _require_unreviewed_of(session, command.video_id, item.file_id)
    _assign(session, command.operation_id, file_id, command.expected_revision, command.video_id)
    revision = q.get_file(session, file_id).revision
    _assess(session, command.operation_id, file_id, revision, command.assessment)
    for item in rejects:
        _assess(session, command.operation_id, item.file_id, item.expected_revision, "rejected")
    return AssignAndDecideResult(
        file_id=file_id,
        video_id=command.video_id,
        assessment=command.assessment,
        rejected_file_ids=[item.file_id for item in rejects],
    )


def keep_one(session: Session, video_id: int, command: KeepOne) -> KeepOneResult:
    """Every listed file must still be an unreviewed file of the video, or nothing changes."""
    decisions: list[tuple[BulkFile, Assessment]] = [
        (command.keep, "kept"),
        *((item, "rejected") for item in command.reject if item.file_id != command.keep.file_id),
    ]
    for item, assessment in decisions:
        _require_unreviewed_of(session, video_id, item.file_id)
        _assess(session, command.operation_id, item.file_id, item.expected_revision, assessment)
    return KeepOneResult(
        kept_file_id=command.keep.file_id,
        rejected_file_ids=[item.file_id for item, _ in decisions[1:]],
    )
