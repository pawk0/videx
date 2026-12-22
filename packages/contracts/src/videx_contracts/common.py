"""Scalar types, enumerations, and shared value objects (docs/API.md section 1)."""

import uuid
from datetime import UTC, datetime
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)

INT64_MAX = 2**63 - 1
# Most entries in one batch request (identification and collection batches).
MAX_BATCH_ITEMS = 100

type Assessment = Literal["unreviewed", "kept", "needs_upgrade", "superseded", "rejected"]
type ClipClassification = Literal["unknown", "clip", "not_clip"]
type DerivationType = Literal["reencode", "remux", "clip_extraction", "assembly", "other_unknown"]
type OriginKind = Literal["website", "url", "magnet"]
type ScanType = Literal["progressive", "interlaced"]
type HashAlgorithm = Literal["blake3"]

ASSESSMENTS: tuple[str, ...] = ("unreviewed", "kept", "needs_upgrade", "superseded", "rejected")
# Assessments of files the catalog keeps, as opposed to ones to review or let go.
ACCEPTED_ASSESSMENTS: tuple[str, ...] = ("kept", "needs_upgrade")
CLIP_CLASSIFICATIONS: tuple[str, ...] = ("unknown", "clip", "not_clip")
DERIVATION_TYPES: tuple[str, ...] = (
    "reencode",
    "remux",
    "clip_extraction",
    "assembly",
    "other_unknown",
)
ORIGIN_KINDS: tuple[str, ...] = ("website", "url", "magnet")
SCAN_TYPES: tuple[str, ...] = ("progressive", "interlaced")

# Derivation types allowing at most one known parent (docs/DESIGN.md "File ancestry").
SINGLE_PARENT_DERIVATIONS: frozenset[str] = frozenset({"reencode", "remux", "clip_extraction"})

Id = Annotated[int, Field(strict=True, ge=1, le=INT64_MAX)]
Revision = Annotated[int, Field(strict=True, ge=1, le=INT64_MAX)]
NonNegativeInt = Annotated[int, Field(strict=True, ge=0, le=INT64_MAX)]
PositiveInt = Annotated[int, Field(strict=True, ge=1, le=INT64_MAX)]

FullHash = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{64}$")]
HashPrefix = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{8,64}$")]


def _normalize_uuid(value: str) -> str:
    if len(value) != 36 or value.count("-") != 4:
        raise ValueError("must be a hyphenated UUID")
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ValueError("must be a UUID") from exc
    return str(parsed)


Uuid = Annotated[str, Field(strict=True), AfterValidator(_normalize_uuid)]


def format_timestamp(value: datetime) -> str:
    """Render a timestamp in the API's fixed ``YYYY-MM-DDTHH:mm:ss.ffffffZ`` form."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


Timestamp = Annotated[
    AwareDatetime,
    AfterValidator(_to_utc),
    PlainSerializer(format_timestamp, return_type=str),
]


def validate_basename(value: str) -> str:
    """Reject values that are not a single path component; never trim or normalize."""
    if value in ("", ".", ".."):
        raise ValueError("must be a nonempty basename")
    if "\x00" in value or "/" in value or "\\" in value:
        raise ValueError("must not contain NUL or path separators")
    return value


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


Basename = Annotated[str, Field(strict=True), AfterValidator(validate_basename)]
NonBlank = Annotated[str, Field(strict=True), AfterValidator(_nonblank)]
Text = Annotated[str, Field(strict=True)]


class Contract(BaseModel):
    """Base for wire models: unknown fields are rejected and values are strictly typed."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    # When true, omitted fields differ from defaults: canonical digests and wire encoding
    # keep omission instead of materializing defaults (docs/API.md section 3).
    presence_sensitive: ClassVar[bool] = False


class Fingerprint(Contract):
    hash_algorithm: HashAlgorithm
    full_hash: FullHash
    byte_size: NonNegativeInt


class PartialFingerprint(Contract):
    hash_algorithm: HashAlgorithm | None
    full_hash: FullHash | None
    byte_size: NonNegativeInt | None

    @model_validator(mode="after")
    def _paired_hash(self) -> PartialFingerprint:
        if (self.hash_algorithm is None) != (self.full_hash is None):
            raise ValueError("hash_algorithm and full_hash must be present together")
        return self

    @property
    def is_provisional(self) -> bool:
        return self.full_hash is None or self.byte_size is None

    def complete(self) -> Fingerprint | None:
        if self.hash_algorithm is None or self.full_hash is None or self.byte_size is None:
            return None
        return Fingerprint(
            hash_algorithm=self.hash_algorithm,
            full_hash=self.full_hash,
            byte_size=self.byte_size,
        )


EMPTY_FINGERPRINT = PartialFingerprint(hash_algorithm=None, full_hash=None, byte_size=None)


class PrimaryVideo(Contract):
    video_codec: NonBlank | None
    width: PositiveInt | None
    height: PositiveInt | None
    scan_type: ScanType | None

    @model_validator(mode="after")
    def _paired_dimensions(self) -> PrimaryVideo:
        if (self.width is None) != (self.height is None):
            raise ValueError("width and height must both be known or both be null")
        return self


UNKNOWN_PRIMARY_VIDEO = PrimaryVideo(video_codec=None, width=None, height=None, scan_type=None)


class TechnicalMetadata(Contract):
    duration_us: NonNegativeInt | None
    container: NonBlank | None
    primary_video: PrimaryVideo
    bitrate_bps: PositiveInt | None
    # Bytes of the primary video stream's packets, without audio or container overhead. A remux
    # keeps it, so it finds other files with the same encode. Has a default, unlike the others,
    # so a collector from before it was added can still save.
    video_stream_bytes: PositiveInt | None = None


UNKNOWN_TECHNICAL = TechnicalMetadata(
    duration_us=None, container=None, primary_video=UNKNOWN_PRIMARY_VIDEO, bitrate_bps=None
)


def validate_origin_value(kind: str, value: str) -> None:
    """Validate an already-trimmed locator for its kind; locators are never rewritten."""
    if not value:
        raise ValueError("origin value must not be blank")
    if kind == "url":
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("url origins must be absolute HTTP(S) URLs")
        if any(ch.isspace() for ch in value):
            raise ValueError("url origins must not contain whitespace")
    elif kind == "magnet" and (not value.startswith("magnet:?") or value == "magnet:?"):
        raise ValueError("magnet origins must be full magnet:? links")


def _trim(value: str) -> str:
    return value.strip()


OriginValue = Annotated[str, Field(strict=True), AfterValidator(_trim)]


class OriginLocator(Contract):
    kind: OriginKind
    value: OriginValue

    @model_validator(mode="after")
    def _valid_locator(self) -> OriginLocator:
        validate_origin_value(self.kind, self.value)
        return self


class OriginInput(Contract):
    """Origin locator plus optional association details; omitting a detail is meaningful."""

    presence_sensitive: ClassVar[bool] = True

    kind: OriginKind
    value: OriginValue
    label: Text | None = None
    notes: Text | None = None

    @model_validator(mode="after")
    def _valid_locator(self) -> OriginInput:
        validate_origin_value(self.kind, self.value)
        return self

    @property
    def locator(self) -> tuple[str, str]:
        return (self.kind, self.value)


class OriginAssociation(Contract):
    origin_id: Id
    kind: OriginKind
    value: str
    label: str | None
    notes: str | None
    added_at: Timestamp
    filenames: list[str]


class Component(Contract):
    id: Id
    component_video_id: Id
    position: NonNegativeInt
    notes: str | None


class RenameEvent(Contract):
    event_id: Uuid
    file_id: Id
    previous_filename: str
    new_filename: str
    completed_at: Timestamp


class ApiWarning(Contract):
    code: str
    message: str
    field: str | None = None
