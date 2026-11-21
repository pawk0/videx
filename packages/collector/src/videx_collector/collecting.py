"""Per-file collection: hash, inspect, identify, save (docs/DESIGN.md "Identification
workflow"). One failure never stops the rest of a batch; a lost response is retried with the
same command and operation ID."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter

from videx_collector.client import ApiError, UncertainOutcome, VidexClient, new_operation_id
from videx_collector.hashing import (
    FileChangedError,
    HashCancelled,
    HashError,
    HashResult,
    hash_file,
)
from videx_collector.inspection import UNKNOWN, Inspection, InspectionError, inspect
from videx_contracts.api.previews import (
    CollectionInput,
    CollectionOrigin,
    CollectionResult,
    CollectionSave,
    Conflict,
    Resolution,
)
from videx_contracts.api.resources import IdentificationResult

VIDEO_EXTENSIONS = frozenset(
    {
        ".mkv", ".mp4", ".m4v", ".mov", ".webm", ".avi", ".wmv", ".flv", ".ts", ".m2ts",
        ".mts", ".mpg", ".mpeg", ".vob", ".ogv", ".3gp", ".rmvb", ".asf", ".divx",
    }
)  # fmt: skip

type CollectState = Literal["queued", "saved", "review", "merge_required", "uncertain", "failed"]

_CONFLICTS: TypeAdapter[list[Conflict]] = TypeAdapter(list[Conflict])


@dataclass
class CollectedFile:
    path: Path
    state: CollectState = "queued"
    message: str = ""
    warnings: list[str] = field(default_factory=list[str])
    hashed: HashResult | None = None
    inspection: Inspection | None = None
    identification: IdentificationResult | None = None
    command: CollectionSave | None = None
    result: CollectionResult | None = None
    conflicts: list[Conflict] = field(default_factory=list[Conflict])

    @property
    def collection(self) -> CollectionInput | None:
        return None if self.command is None else self.command.collection()


def expand_selection(paths: Iterable[Path], include_subfolders: bool) -> list[Path]:
    """Explicit files always; folders contribute video files (recursively only if asked)."""
    seen: set[Path] = set()
    out: list[Path] = []
    for path in paths:
        candidates: list[Path]
        if path.is_dir():
            walker = path.rglob("*") if include_subfolders else path.iterdir()
            candidates = sorted(
                p for p in walker if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
            )
        elif path.is_file():
            candidates = [path]
        else:
            continue
        for candidate in candidates:
            key = candidate.resolve()
            if key not in seen:
                seen.add(key)
                out.append(candidate)
    return out


def collect_one(
    client: VidexClient,
    path: Path,
    ffprobe: str | None = None,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    origins: list[CollectionOrigin] | None = None,
) -> CollectedFile:
    """Collect one file; `origins` are user-confirmed origins sent with the save."""
    item = CollectedFile(path)
    try:
        item.hashed = hash_file(path, progress, cancelled)
    except HashCancelled:
        item.message = "Cancelled before it was saved."  # Stays queued for the next Collect.
        return item
    except FileChangedError:
        item.state, item.message = "failed", "The file changed while it was read; try again."
        return item
    except HashError as exc:
        item.state, item.message = "failed", f"Hashing failed: {exc}"
        return item
    try:
        item.inspection = inspect(path, ffprobe)
    except InspectionError as exc:
        item.inspection = UNKNOWN
        item.warnings.append(f"Inspection failed: {exc}. Saved without technical metadata.")
    item.warnings.extend(item.inspection.warnings)
    if not item.hashed.snapshot.matches(path):
        # Never combine a hash and metadata from different versions of the file.
        item.state, item.message = "failed", "The file changed during collection; try again."
        item.hashed = None
        return item

    fingerprint = item.hashed.fingerprint
    technical = item.inspection.technical
    try:
        item.identification = client.identify(fingerprint, path.name, technical)
    except (ApiError, UncertainOutcome) as exc:
        item.warnings.append(f"Identification unavailable: {exc}")
    item.command = CollectionSave(
        operation_id=new_operation_id(),
        fingerprint=fingerprint,
        filename=path.name,
        technical=technical,
        origins=origins or [],
    )
    save(client, item)
    return item


def save(client: VidexClient, item: CollectedFile) -> None:
    """Send (or resend, unchanged) the item's collection command."""
    if item.command is None:
        return
    try:
        result, _ = client.save_collection(item.command)
    except UncertainOutcome as exc:
        item.state = "uncertain"
        item.message = f"No answer from the server; retry to confirm the save. ({exc})"
        return
    except ApiError as exc:
        if exc.code == "collection_review_required":
            item.state = "review"
            item.conflicts = _CONFLICTS.validate_python(exc.details.get("conflicts", []))
            item.message = "Collected values differ from the catalog; review them."
        elif exc.code == "merge_required":
            item.state = "merge_required"
            item.message = "Matches a provisional record; merge it in the catalog."
        else:
            item.state, item.message = "failed", exc.message
        return
    item.result = result
    item.state = "saved"
    item.message = f"{'New' if result.created else 'Known'} file #{result.file_id}"


def resolve_review(client: VidexClient, item: CollectedFile, resolutions: list[Resolution]) -> None:
    """Preview the reviewed choices and, if ready, commit them as a new command."""
    collection = item.collection
    if collection is None:
        return
    try:
        preview = client.collection_preview(collection, resolutions)
    except (ApiError, UncertainOutcome) as exc:
        item.message = f"Review preview failed: {exc}"
        return
    item.conflicts = preview.conflicts
    if preview.status != "ready" or preview.preview_token is None:
        item.state, item.message = "review", f"Preview is {preview.status}; choose every value."
        return
    item.command = CollectionSave(
        operation_id=new_operation_id(),
        fingerprint=collection.fingerprint,
        filename=collection.filename,
        technical=collection.technical,
        origins=collection.origins,
        preview_token=preview.preview_token,
    )
    save(client, item)
