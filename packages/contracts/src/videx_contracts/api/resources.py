"""Read models: resources, pages, identification (docs/API.md sections 2 and 4)."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from videx_contracts.common import (
    MAX_BATCH_ITEMS,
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
    PositiveInt,
    Revision,
    TechnicalMetadata,
    Timestamp,
)
from videx_contracts.detections import ChecksRun, Detection


class ServerInfo(Contract):
    """Unlike other wire models, unknown fields are ignored: a collector asks for this first, and
    a newer server's added fields must not make it look broken (docs/API.md section 2)."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    api_version: str
    server_time: Timestamp
    hash_algorithms: list[str]
    preview_ttl_seconds: int
    receipt_retention: Literal["indefinite"]
    # Added after 0.18.0; None when an older server leaves them out.
    server_version: str | None = None
    max_batch_items: PositiveInt | None = None
    # Added after 0.19.0, with the checks split in two groups; None from an older server.
    probe_checks_version: PositiveInt | None = None
    read_checks_version: PositiveInt | None = None
    # The one version of the checks before the split. Servers since report 8, which no
    # collector up to 0.19.0 runs, so those ask to be upgraded; newer collectors ignore it.
    detector_version: PositiveInt | None = None


class Page[T](Contract):
    items: list[T]
    next_cursor: str | None


class VideoSummary(Contract):
    id: Id
    revision: Revision
    name: str
    clip_classification: ClipClassification
    source_video_id: Id | None
    not_wanted: bool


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
    # The stored detected-issue set (docs/DESIGN.md "Detected issues"): the last run of each
    # group of checks (None while that group never ran), and whether both groups ran every
    # check; all three None when no set was ever recorded. Detections are sorted by code and
    # include dismissed ones.
    probe_checks: ChecksRun | None
    read_checks: ChecksRun | None
    detections_complete: bool | None
    detections: list[Detection]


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
    """What the catalog knows about one local file: its exact record and its identity tag.

    Possible matches are not part of identification; the browser shows them on a file's page."""

    fingerprint: Fingerprint
    filename: Basename


type IdentityHintStatus = Literal[
    "absent", "consistent", "conflicting", "ambiguous", "malformed", "unresolved"
]


class IdentityHint(Contract):
    status: IdentityHintStatus
    candidate_file_ids: list[Id]


class IdentificationResult(Contract):
    exact_match: FileSummary | None
    identity_hint: IdentityHint
    warnings: list[ApiWarning]


class IdentificationBatchRequest(Contract):
    """Several identifications answered from one catalog read (docs/API.md section 4)."""

    items: Annotated[list[IdentificationRequest], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]


class IdentificationBatchResult(Contract):
    """One result per request item, in the same order."""

    items: list[IdentificationResult]
