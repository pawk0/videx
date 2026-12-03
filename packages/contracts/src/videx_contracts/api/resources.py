"""Read models: resources, pages, identification (docs/API.md sections 2 and 4)."""

from typing import Annotated, Literal

from pydantic import Field

from videx_contracts.common import (
    MAX_BATCH_ITEMS,
    UNKNOWN_TECHNICAL,
    ApiWarning,
    Assessment,
    Basename,
    ClipClassification,
    Component,
    Contract,
    DerivationType,
    Fingerprint,
    Id,
    OriginAssociation,
    PartialFingerprint,
    Revision,
    TechnicalMetadata,
    Timestamp,
)


class ServerInfo(Contract):
    api_version: str
    server_time: Timestamp
    hash_algorithms: list[str]
    preview_ttl_seconds: int
    receipt_retention: Literal["indefinite"]


class Page[T](Contract):
    items: list[T]
    next_cursor: str | None


class VideoSummary(Contract):
    id: Id
    revision: Revision
    name: str
    clip_classification: ClipClassification
    source_video_id: Id | None


class Video(VideoSummary):
    notes: str | None
    components: list[Component]


type VideoReferenceKind = Literal["assigned_file", "clip_source", "component"]


class VideoReference(Contract):
    kind: VideoReferenceKind
    owner_id: Id
    occurrence_id: Id | None


class FileSummary(Contract):
    id: Id
    revision: Revision
    video_id: Id | None
    fingerprint: PartialFingerprint
    is_provisional: bool
    assessment: Assessment
    derivation_type: DerivationType | None
    technical: TechnicalMetadata
    flaws: str | None


class File(FileSummary):
    notes: str | None
    parent_file_ids: list[Id]
    filenames: list[str]
    origins: list[OriginAssociation]


class RestorableFilename(Contract):
    filename: str


class IdentityHintsResponse(Contract):
    candidates: list[FileSummary]
    verified: Literal[False]


class IdentificationRequest(Contract):
    fingerprint: Fingerprint
    filename: Basename
    technical: TechnicalMetadata = UNKNOWN_TECHNICAL


type IdentityHintStatus = Literal[
    "absent", "consistent", "conflicting", "ambiguous", "malformed", "unresolved"
]


class IdentityHint(Contract):
    status: IdentityHintStatus
    candidate_file_ids: list[Id]


type SuggestionReason = Literal[
    "filename_similarity",
    "title_similarity",
    "duration_match",
    "duration_similarity",
    "duration_mismatch",
    "technical_similarity",
    "partial_hash_match",
    "size_match",
    "fingerprint_conflict",
]


class Suggestion(Contract):
    kind: Literal["video", "provisional_file"]
    id: Id
    score: Annotated[float, Field(ge=0, le=1)]
    """Provisional ranking strength; results are already ordered, ties broken by ID."""
    reasons: list[SuggestionReason]


class IdentificationResult(Contract):
    exact_match: FileSummary | None
    identity_hint: IdentityHint
    suggestions: list[Suggestion]
    warnings: list[ApiWarning]


class IdentificationBatchRequest(Contract):
    """Several identifications answered from one catalog read (docs/API.md section 4)."""

    items: Annotated[list[IdentificationRequest], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]


class IdentificationBatchResult(Contract):
    """One result per request item, in the same order."""

    items: list[IdentificationResult]
