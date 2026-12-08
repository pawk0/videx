"""Collection, signed previews, database actions, and renames (docs/API.md sections 6-8)."""

from typing import Annotated, ClassVar, Literal

from pydantic import Field, JsonValue, model_validator

from videx_contracts.api.commands import Acknowledgment, Mutation
from videx_contracts.common import (
    MAX_BATCH_ITEMS,
    UNKNOWN_TECHNICAL,
    ApiWarning,
    Assessment,
    Basename,
    Contract,
    Fingerprint,
    Id,
    OriginInput,
    Revision,
    TechnicalMetadata,
    Timestamp,
    Uuid,
)
from videx_contracts.detections import DetectionSet
from videx_contracts.errors import ErrorBody

PREVIEW_TTL_SECONDS = 1800

# ---------------------------------------------------------------- conflicts


type ResolutionChoice = Literal["current", "incoming", "value"]


class Conflict(Contract):
    key: str
    current: JsonValue
    incoming: JsonValue
    choices: list[ResolutionChoice]


class Resolution(Contract):
    presence_sensitive: ClassVar[bool] = True

    key: str
    choice: ResolutionChoice
    value: JsonValue = None

    @model_validator(mode="after")
    def _value_only_for_value_choice(self) -> Resolution:
        has_value = "value" in self.model_fields_set
        if (self.choice == "value") != has_value:
            raise ValueError("value is required exactly when choice is 'value'")
        return self


class Blocker(Contract):
    code: str
    message: str
    details: dict[str, JsonValue] = {}


def _unique_resolution_keys(resolutions: list[Resolution]) -> None:
    keys = [r.key for r in resolutions]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate resolution keys")


# ---------------------------------------------------------------- collection


class CollectionOrigin(Contract):
    origin: OriginInput
    associate_filename: bool


class CollectionInput(Contract):
    fingerprint: Fingerprint
    filename: Basename
    technical: TechnicalMetadata = UNKNOWN_TECHNICAL
    origins: list[CollectionOrigin] = []
    # None: the collector makes no claim about detected issues; the stored set stays.
    detections: DetectionSet | None = None

    @model_validator(mode="after")
    def _distinct_locators(self) -> CollectionInput:
        locators = [o.origin.locator for o in self.origins]
        if len(set(locators)) != len(locators):
            raise ValueError("origins contain the same locator more than once")
        return self


class CollectionSave(CollectionInput, Mutation):
    preview_token: str | None = None

    def collection(self) -> CollectionInput:
        # Pass the nested models through unchanged so origin detail omission is preserved.
        return CollectionInput(
            fingerprint=self.fingerprint,
            filename=self.filename,
            technical=self.technical,
            origins=self.origins,
            detections=self.detections,
        )


class CollectionPreviewRequest(Contract):
    collection: CollectionInput
    complete_file_id: Id | None = None
    resolutions: list[Resolution] = []

    @model_validator(mode="after")
    def _valid(self) -> CollectionPreviewRequest:
        _unique_resolution_keys(self.resolutions)
        return self


class CollectionResult(Contract):
    file_id: Id
    revision: Revision
    created: bool


class CollectionBatchRequest(Contract):
    """Several collection saves in one request; each is its own command (docs/API.md
    section 6). Not atomic: every item commits or fails on its own."""

    items: Annotated[list[CollectionSave], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]

    @model_validator(mode="after")
    def _distinct_operation_ids(self) -> CollectionBatchRequest:
        ids = [item.operation_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("items contain the same operation_id more than once")
        return self


class CollectionBatchSaved(Contract):
    """The item's acknowledgment, exactly as ``POST /collections`` would have returned it."""

    status: Literal["saved"]
    acknowledgment: Acknowledgment
    replayed: bool


class CollectionBatchFailed(Contract):
    """The error ``POST /collections`` would have returned for the item; nothing was saved."""

    status: Literal["error"]
    http_status: int
    error: ErrorBody


type CollectionBatchItem = Annotated[
    CollectionBatchSaved | CollectionBatchFailed, Field(discriminator="status")
]


class CollectionBatchResult(Contract):
    """One outcome per request item, in the same order."""

    items: list[CollectionBatchItem]


# ---------------------------------------------------------------- preview envelope


type PreviewStatus = Literal["ready", "needs_resolution", "blocked", "unchanged"]
type PreviewAction = Literal[
    "collection",
    "replace",
    "keep_encode_supersede_source",
    "correct_fingerprint",
    "complete_fingerprint",
    "merge_provisional",
    "merge_video",
    "rename",
]


class PreviewEnvelope(Contract):
    action: PreviewAction
    status: PreviewStatus
    issued_at: Timestamp
    expires_at: Timestamp
    preview_token: str | None
    proposal: dict[str, JsonValue]
    conflicts: list[Conflict]
    warnings: list[ApiWarning]


# ---------------------------------------------------------------- database actions


class ReplaceParams(Contract):
    old_file_id: Id
    replacement_file_id: Id


class KeepEncodeParams(Contract):
    file_id: Id


class CorrectFingerprintParams(Contract):
    file_id: Id
    fingerprint: Fingerprint
    same_bytes_confirmed: Literal[True]


class CompleteFingerprintParams(Contract):
    file_id: Id
    fingerprint: Fingerprint
    same_file_confirmed: Literal[True]


class MergeParams(Contract):
    provisional_file_id: Id
    survivor_file_id: Id
    same_file_confirmed: Literal[True]
    collection: CollectionInput | None = None


class MergeVideoParams(Contract):
    duplicate_video_id: Id
    survivor_video_id: Id
    same_video_confirmed: Literal[True]


class _ActionPreviewBase(Contract):
    resolutions: list[Resolution] = []

    @model_validator(mode="after")
    def _valid(self) -> _ActionPreviewBase:
        _unique_resolution_keys(self.resolutions)
        return self


class ReplacePreviewRequest(_ActionPreviewBase):
    action: Literal["replace"]
    parameters: ReplaceParams


class KeepEncodePreviewRequest(_ActionPreviewBase):
    action: Literal["keep_encode_supersede_source"]
    parameters: KeepEncodeParams


class CorrectFingerprintPreviewRequest(_ActionPreviewBase):
    action: Literal["correct_fingerprint"]
    parameters: CorrectFingerprintParams


class CompleteFingerprintPreviewRequest(_ActionPreviewBase):
    action: Literal["complete_fingerprint"]
    parameters: CompleteFingerprintParams


class MergePreviewRequest(_ActionPreviewBase):
    action: Literal["merge_provisional"]
    parameters: MergeParams


class MergeVideoPreviewRequest(_ActionPreviewBase):
    action: Literal["merge_video"]
    parameters: MergeVideoParams


type ActionPreviewRequest = Annotated[
    ReplacePreviewRequest
    | KeepEncodePreviewRequest
    | CorrectFingerprintPreviewRequest
    | CompleteFingerprintPreviewRequest
    | MergePreviewRequest
    | MergeVideoPreviewRequest,
    Field(discriminator="action"),
]

ACTION_KINDS: dict[str, str] = {
    "replace": "file.replace.v1",
    "keep_encode_supersede_source": "file.keep_encode.v1",
    "correct_fingerprint": "file.fingerprint.correct.v1",
    "complete_fingerprint": "file.fingerprint.complete.v1",
    "merge_provisional": "file.merge.v1",
    "merge_video": "video.merge.v1",
}


class ActionCommit(Mutation):
    preview_token: str


class ChangedFile(Contract):
    file_id: Id
    revision: Revision
    assessment: Assessment


class StatusChangeResult(Contract):
    changed_files: list[ChangedFile]


class FingerprintResult(Contract):
    file_id: Id
    revision: Revision


class RelatedFileRevision(Contract):
    file_id: Id
    revision: Revision


class MergeResult(Contract):
    removed_file_id: Id
    survivor_file_id: Id
    revision: Revision
    changed_related_files: list[RelatedFileRevision]


class RelatedVideoRevision(Contract):
    video_id: Id
    revision: Revision


class VideoMergeResult(Contract):
    removed_video_id: Id
    survivor_video_id: Id
    revision: Revision
    changed_files: list[RelatedFileRevision]
    changed_related_videos: list[RelatedVideoRevision]


# ---------------------------------------------------------------- renames


type RenameMode = Literal["normal", "restore"]
type TagKind = Literal["identity", "resolution", "codec", "vertical", "clip"]


class RenamePreviewRequest(Contract):
    mode: RenameMode
    file_id: Id
    fingerprint: Fingerprint
    current_filename: Basename
    restore_filename: Basename | None = None

    @model_validator(mode="after")
    def _valid(self) -> RenamePreviewRequest:
        if (self.mode == "restore") != (self.restore_filename is not None):
            raise ValueError("restore_filename is required exactly for restore mode")
        return self


class RenamePreviewBatchRequest(Contract):
    """Several rename previews answered from one catalog read (docs/API.md section 8)."""

    items: Annotated[list[RenamePreviewRequest], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]


class RenamePreviewBatchPreviewed(Contract):
    """The envelope ``POST /rename-previews`` would have returned for the item."""

    status: Literal["previewed"]
    preview: PreviewEnvelope


class RenamePreviewBatchFailed(Contract):
    """The error ``POST /rename-previews`` would have returned for the item."""

    status: Literal["error"]
    http_status: int
    error: ErrorBody


type RenamePreviewBatchItem = Annotated[
    RenamePreviewBatchPreviewed | RenamePreviewBatchFailed, Field(discriminator="status")
]


class RenamePreviewBatchResult(Contract):
    """One outcome per request item, in the same order."""

    items: list[RenamePreviewBatchItem]


class TagChange(Contract):
    kind: TagKind
    before: str | None
    after: str | None


class RenameCheckRequest(Contract):
    preview_token: str


class RenameCheckResponse(Contract):
    execution_permit: str
    checked_at: Timestamp
    expires_at: Timestamp


class RenameReport(Mutation):
    event_id: Uuid
    execution_permit: str
    completed_at: Timestamp

    @model_validator(mode="after")
    def _ids_match(self) -> RenameReport:
        if self.operation_id != self.event_id:
            raise ValueError("operation_id must equal event_id")
        return self


class RenameReportResult(Contract):
    event_id: Uuid
    file_id: Id
    revision: Revision
