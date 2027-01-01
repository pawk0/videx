"""Ordinary catalog commands and acknowledgments (docs/API.md sections 3 and 5).

Commands keep ``model_fields_set`` meaningful: on PATCH-style commands an omitted field
means "unchanged" while an explicit ``null`` means "clear" where clearing is allowed.
"""

from typing import ClassVar, Literal

from pydantic import JsonValue, model_validator

from videx_contracts.common import (
    EMPTY_FINGERPRINT,
    UNKNOWN_TECHNICAL,
    Assessment,
    Basename,
    ClipClassification,
    Contract,
    DerivationType,
    Id,
    NonBlank,
    NonNegativeInt,
    OriginInput,
    OriginLocator,
    PartialFingerprint,
    PositiveInt,
    PrimaryVideo,
    Revision,
    TechnicalMetadata,
    Text,
    Uuid,
)
from videx_contracts.detections import DetectionCode


class PatchContract(Contract):
    """A command whose omitted fields mean "unchanged"; listed fields may not be ``null``."""

    presence_sensitive: ClassVar[bool] = True
    not_nullable: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="after")
    def _reject_forbidden_nulls(self) -> PatchContract:
        for name in self.not_nullable & self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class Acknowledgment(Contract):
    result_version: Literal[1]
    operation_id: Uuid
    operation_kind: str
    result: dict[str, JsonValue]


class Mutation(Contract):
    operation_id: Uuid


class RevisionedMutation(Mutation):
    expected_revision: Revision


def _no_duplicate_locators(origins: list[OriginInput]) -> None:
    seen: set[tuple[str, str]] = set()
    for origin in origins:
        if origin.locator in seen:
            raise ValueError("origins contain the same locator more than once")
        seen.add(origin.locator)


# ---------------------------------------------------------------- videos


class NewComponentInput(Contract):
    component_video_id: Id
    position: NonNegativeInt
    notes: Text | None = None


class ComponentInput(PatchContract):
    """An occurrence in a full replacement list; ``id`` names an existing occurrence."""

    not_nullable: ClassVar[frozenset[str]] = frozenset({"id"})

    id: Id | None = None
    component_video_id: Id
    position: NonNegativeInt
    notes: Text | None = None


def _check_component_list(positions: list[int], ids: list[int]) -> None:
    if len(set(positions)) != len(positions):
        raise ValueError("component positions must be distinct")
    if len(set(ids)) != len(ids):
        raise ValueError("component occurrence IDs may appear only once")


class VideoCreate(Mutation):
    name: NonBlank
    notes: Text | None = None
    clip_classification: ClipClassification = "unknown"
    source_video_id: Id | None = None
    components: list[NewComponentInput] = []

    @model_validator(mode="after")
    def _valid(self) -> VideoCreate:
        _check_component_list([c.position for c in self.components], [])
        return self


class VideoEdit(RevisionedMutation, PatchContract):
    not_nullable: ClassVar[frozenset[str]] = frozenset(
        {"name", "clip_classification", "not_wanted", "components"}
    )

    name: NonBlank | None = None
    notes: Text | None = None
    clip_classification: ClipClassification | None = None
    source_video_id: Id | None = None
    not_wanted: bool | None = None
    components: list[ComponentInput] | None = None

    @model_validator(mode="after")
    def _valid(self) -> VideoEdit:
        if self.components is not None:
            _check_component_list(
                [c.position for c in self.components],
                [c.id for c in self.components if c.id is not None],
            )
        return self


class DeleteCommand(RevisionedMutation):
    pass


# ---------------------------------------------------------------- files


class FileOriginInput(OriginInput):
    filenames: list[Basename] = []


class FileCreate(Mutation):
    video_id: Id | None = None
    fingerprint: PartialFingerprint = EMPTY_FINGERPRINT
    technical: TechnicalMetadata = UNKNOWN_TECHNICAL
    assessment: Assessment = "unreviewed"
    derivation_type: DerivationType | None = None
    parent_file_ids: list[Id] = []
    notes: Text | None = None
    flaws: Text | None = None
    filenames: list[Basename] = []
    origins: list[FileOriginInput] = []

    @model_validator(mode="after")
    def _valid(self) -> FileCreate:
        if len(set(self.parent_file_ids)) != len(self.parent_file_ids):
            raise ValueError("parent_file_ids must not contain duplicates")
        if len(set(self.filenames)) != len(self.filenames):
            raise ValueError("filenames must not contain duplicates")
        _no_duplicate_locators(list(self.origins))
        names = set(self.filenames)
        for origin in self.origins:
            if not set(origin.filenames) <= names:
                raise ValueError("origin filenames must be listed in this entry's filenames")
        if not self.filenames and not self.origins and self.fingerprint.full_hash is None:
            raise ValueError("a manual file needs at least a filename, an origin, or a full hash")
        return self


class TechnicalPatch(PatchContract):
    not_nullable: ClassVar[frozenset[str]] = frozenset({"primary_video"})

    duration_us: NonNegativeInt | None = None
    container: NonBlank | None = None
    primary_video: PrimaryVideo | None = None
    bitrate_bps: PositiveInt | None = None


class FileEdit(RevisionedMutation, PatchContract):
    not_nullable: ClassVar[frozenset[str]] = frozenset(
        {"fingerprint", "technical", "parent_file_ids"}
    )

    video_id: Id | None = None
    fingerprint: PartialFingerprint | None = None
    technical: TechnicalPatch | None = None
    derivation_type: DerivationType | None = None
    parent_file_ids: list[Id] | None = None
    notes: Text | None = None
    flaws: Text | None = None

    @model_validator(mode="after")
    def _valid(self) -> FileEdit:
        ids = self.parent_file_ids
        if ids is not None and len(set(ids)) != len(ids):
            raise ValueError("parent_file_ids must not contain duplicates")
        return self


class FilenamesAdd(RevisionedMutation):
    filenames: list[Basename]

    @model_validator(mode="after")
    def _valid(self) -> FilenamesAdd:
        if not self.filenames:
            raise ValueError("filenames must not be empty")
        if len(set(self.filenames)) != len(self.filenames):
            raise ValueError("filenames must not contain duplicates")
        return self


class AssessmentSet(RevisionedMutation):
    assessment: Assessment


class DetectionDismissal(RevisionedMutation):
    """Dismiss, or restore, one detected issue the file has (docs/API.md section 5)."""

    code: DetectionCode
    dismissed: bool


# ---------------------------------------------------------------- origin associations


class FileOriginAttach(RevisionedMutation):
    origin: OriginInput
    filenames: list[Basename] = []

    @model_validator(mode="after")
    def _valid(self) -> FileOriginAttach:
        if len(set(self.filenames)) != len(self.filenames):
            raise ValueError("filenames must not contain duplicates")
        return self


class OriginEdit(RevisionedMutation, PatchContract):
    label: Text | None = None
    notes: Text | None = None

    @model_validator(mode="after")
    def _valid(self) -> OriginEdit:
        if not self.model_fields_set & {"label", "notes"}:
            raise ValueError("supply label, notes, or both")
        return self


class OriginCorrect(RevisionedMutation):
    destination: OriginLocator
    label: Text | None
    notes: Text | None


class OriginRemove(RevisionedMutation):
    pass


class OriginFilenames(RevisionedMutation):
    add: list[Basename] = []
    remove: list[Basename] = []

    @model_validator(mode="after")
    def _valid(self) -> OriginFilenames:
        if set(self.add) & set(self.remove):
            raise ValueError("add and remove must be disjoint")
        if len(set(self.add)) != len(self.add) or len(set(self.remove)) != len(self.remove):
            raise ValueError("lists must not contain duplicates")
        return self


# ---------------------------------------------------------------- results


class VideoResult(Contract):
    video_id: Id
    revision: Revision


class FileResult(Contract):
    file_id: Id
    revision: Revision


class DeletedVideoResult(Contract):
    video_id: Id
    deleted: Literal[True]


class DeletedFileResult(Contract):
    file_id: Id
    deleted: Literal[True]


class OriginResult(Contract):
    file_id: Id
    revision: Revision
    origin_id: Id


class AssessmentResult(Contract):
    file_id: Id
    revision: Revision
    assessment: Assessment
