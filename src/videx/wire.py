"""The JSON the collector and server exchange (docs/DESIGN.md "Collector API").

Only what both sides must agree on lives here. Unknown fields are rejected and values are
strictly typed, so a mismatch fails loudly at the boundary instead of deep in either side.
"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

type Assessment = Literal["unreviewed", "kept", "needs_upgrade", "superseded", "rejected"]
type ScanType = Literal["progressive", "interlaced"]
# What a filename's identity tag says about the file it is on.
type TagStatus = Literal["absent", "consistent", "stale", "conflicting", "malformed"]

ASSESSMENTS: tuple[Assessment, ...] = (
    "unreviewed",
    "kept",
    "needs_upgrade",
    "superseded",
    "rejected",
)
MAX_BATCH = 100
INT64_MAX = 2**63 - 1

Id = Annotated[int, Field(ge=1, le=INT64_MAX)]
Count = Annotated[int, Field(ge=0, le=INT64_MAX)]
Positive = Annotated[int, Field(ge=1, le=INT64_MAX)]
FullHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def check_basename(value: str) -> str:
    """A single path component, kept exactly as given (never trimmed or normalized)."""
    if value in ("", ".", "..") or any(c in value for c in "\x00/\\"):
        raise ValueError("must be a file name without folders")
    return value


Basename = Annotated[str, AfterValidator(check_basename)]


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Fingerprint(Wire):
    """BLAKE3 of the whole file plus its size: what makes two files the same bytes."""

    full_hash: FullHash
    byte_size: Count


class Technical(Wire):
    """What media inspection found; ``None`` means unknown, never zero or a guess."""

    duration_us: Count | None = None
    container: str | None = None
    video_codec: str | None = None
    width: Positive | None = None
    height: Positive | None = None
    scan_type: ScanType | None = None
    bitrate_bps: Positive | None = None

    @model_validator(mode="after")
    def _paired_dimensions(self) -> Technical:
        if (self.width is None) != (self.height is None):
            raise ValueError("width and height must be known together")
        return self


class CollectItem(Wire):
    fingerprint: Fingerprint
    filename: Basename
    technical: Technical = Technical()


class CollectRequest(Wire):
    items: Annotated[list[CollectItem], Field(min_length=1, max_length=MAX_BATCH)]
    # Where these files came from (a site name, page URL, or magnet link), when the user said.
    origin: Annotated[str, Field(min_length=1)] | None = None


class Collected(Wire):
    file_id: Id
    created: bool
    video_id: Id | None
    assessment: Assessment
    # Values this copy reported that differ from the catalog's, which kept its own.
    warnings: list[str]


class CollectResponse(Wire):
    items: list[Collected]


class FileInfo(Wire):
    id: Id
    video_id: Id | None
    assessment: Assessment
    full_hash: FullHash | None
    byte_size: Count | None
    filenames: list[str]
    # Earlier names from the file's rename history, which "Restore name" can go back to.
    restorable: list[str]


class FilesResponse(Wire):
    items: list[FileInfo]


class RenamePlanRequest(Wire):
    fingerprint: Fingerprint
    filename: Basename


class RenameReady(Wire):
    kind: Literal["rename"] = "rename"
    new_filename: Basename
    warnings: list[str]


class RenameUnchanged(Wire):
    kind: Literal["unchanged"] = "unchanged"
    warnings: list[str]


class RenameBlocked(Wire):
    kind: Literal["blocked"] = "blocked"
    reasons: list[str]


type RenamePlan = Annotated[
    RenameReady | RenameUnchanged | RenameBlocked, Field(discriminator="kind")
]


class RenamePlanResponse(Wire):
    plan: RenamePlan


class RenameReport(Wire):
    """A rename that already happened on disk. ``event_id`` makes a resend harmless."""

    event_id: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
    fingerprint: Fingerprint
    previous_filename: Basename
    new_filename: Basename
    # FastAPI validates parsed JSON as Python values, where strict mode refuses an ISO string.
    completed_at: Annotated[datetime, Field(strict=False)]


class ServerInfo(Wire):
    version: str
