"""Check, rename, and report sequence with local destination checks (docs/API.md section 8).

Per file: the server check issues an execution permit; the collector re-verifies the local
snapshot, destination, and approval deadline; renames once without overwriting; then reports.
If the report fails, the batch stops and the report stays in memory for retry, never
repeating or undoing the local rename.
"""

import dataclasses
import errno
import os
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from videx_collector.client import ApiError, PreviewOutcome, UncertainOutcome, VidexClient
from videx_collector.hashing import HashResult
from videx_collector.lifecycle import Lifecycle, SavedFile
from videx_contracts.api.previews import (
    Blocker,
    PreviewEnvelope,
    RenamePreviewRequest,
    RenameReport,
)
from videx_contracts.common import validate_basename

WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
WINDOWS_INVALID = frozenset('<>:"/\\|?*')

type RenameState = Literal[
    "new",
    "ready",
    "unchanged",
    "blocked",
    "skipped",
    "paused",
    "failed",
    "pending_report",
    "reported",
    "report_rejected",
]

# A preview can be fetched again for any item whose local file was not renamed yet.
_PREVIEWABLE: frozenset[RenameState] = frozenset(
    {"new", "ready", "unchanged", "blocked", "skipped", "paused", "failed"}
)
# The local file was renamed: never preview or rename it again in this batch.
RENAMED: frozenset[RenameState] = frozenset({"pending_report", "reported", "report_rejected"})
TRANSITIONS: dict[RenameState, frozenset[RenameState]] = {
    "new": frozenset({"ready", "unchanged", "blocked", "skipped", "failed"}),
    "ready": frozenset[RenameState]({"paused", "failed", "skipped", "new"}) | RENAMED,
    "unchanged": frozenset({"new"}),
    "blocked": frozenset({"new"}),
    "skipped": frozenset({"new"}),
    "paused": frozenset({"new"}),
    "failed": frozenset({"new"}),
    "pending_report": RENAMED,
    "reported": frozenset(),
    "report_rejected": frozenset(),
}


_BLOCKERS: TypeAdapter[list[Blocker]] = TypeAdapter(list[Blocker])


def blocker_messages(preview: PreviewEnvelope) -> list[str]:
    """The messages of a preview's blockers; an unreadable list gives none."""
    try:
        blockers = _BLOCKERS.validate_python(preview.proposal.get("blockers", []), strict=False)
    except ValidationError:
        return []
    return [b.message or b.code for b in blockers]


def destination_problem(name: str, platform: str = sys.platform) -> str | None:
    """Platform validity of a destination basename; never truncates or rewrites it."""
    try:
        validate_basename(name)
    except ValueError as exc:
        return str(exc)
    if platform.startswith("win"):
        if any(ch in WINDOWS_INVALID or ord(ch) < 32 for ch in name):
            return "contains characters Windows does not allow in filenames"
        if name.endswith((".", " ")):
            return "ends with a dot or space, which Windows does not allow"
        if name.split(".")[0].rstrip(" ").upper() in WINDOWS_RESERVED:
            return "is a reserved device name on Windows"
        if len(name.encode("utf-16-le")) // 2 > 255:
            return "is longer than 255 characters"
    elif len(name.encode("utf-8")) > 255:
        return "is longer than 255 bytes"
    return None


def destination_occupied(source: Path, destination: Path) -> bool:
    if not os.path.lexists(destination):
        return False
    try:
        # A case-only rename on a case-insensitive filesystem points at the same file.
        return not source.samefile(destination)
    except OSError:
        return True


def rename_no_replace(source: Path, destination: Path) -> None:
    """Rename without ever overwriting an existing destination."""
    if destination_occupied(source, destination):
        raise FileExistsError(errno.EEXIST, "destination exists", str(destination))
    if os.name == "nt":
        source.rename(destination)  # Windows refuses to replace an existing file.
        return
    try:
        os.link(source, destination)  # Fails atomically when the destination exists.
    except FileExistsError:
        raise
    except OSError:
        # Filesystems without hard links: the check above leaves a small accepted race.
        source.rename(destination)
        return
    source.unlink()


@dataclass
class RenameItem(Lifecycle[RenameState]):
    TRANSITIONS = TRANSITIONS
    NOUN = "rename"

    path: Path
    file_id: int
    hashed: HashResult
    mode: Literal["normal", "restore"] = "normal"
    restore_filename: str | None = None
    preview: PreviewEnvelope | None = None
    state: RenameState = "new"
    message: str = ""
    warnings: list[str] = field(default_factory=list[str])
    pending: RenameReport | None = None
    renamed_to: Path | None = None

    @classmethod
    def of(cls, saved: SavedFile, mode: Literal["normal", "restore"] = "normal") -> RenameItem:
        return cls(saved.path, saved.file_id, saved.hashed, mode)

    @property
    def previewable(self) -> bool:
        return self.state in _PREVIEWABLE

    def renames(self, saved: SavedFile) -> bool:
        """Whether this rename is of ``saved``: the same record and the same local snapshot."""
        return (self.file_id, self.hashed) == (saved.file_id, saved.hashed)

    def reset(self) -> None:
        """Back to "new" before fetching a fresh preview."""
        if self.state != "new":
            self.move_to("new", "")
        self.preview = None
        self.warnings = []

    def copy(self) -> RenameItem:
        """An independent copy for background work; the lists it changes are not shared."""
        return dataclasses.replace(self, warnings=list(self.warnings))

    @property
    def new_filename(self) -> str | None:
        if self.preview is None:
            return None
        value = self.preview.proposal.get("new_filename")
        return value if isinstance(value, str) else None


def preview_request(item: RenameItem) -> RenamePreviewRequest:
    return RenamePreviewRequest(
        mode=item.mode,
        file_id=item.file_id,
        fingerprint=item.hashed.fingerprint,
        current_filename=item.path.name,
        restore_filename=item.restore_filename,
    )


def preview_item(client: VidexClient, item: RenameItem) -> None:
    """Fetch the server proposal and add local destination checks."""
    apply_preview(item, client.rename_preview(preview_request(item)))


def preview_items(
    client: VidexClient,
    items: list[RenameItem],
    on_update: Callable[[RenameItem], None] | None = None,
) -> None:
    """Preview the items as ``preview_item`` would, ``client.batch_limit`` to a request.

    A failure fails only the items it covers: one item's error, or a whole request's."""
    size = client.batch_limit
    for start in range(0, len(items), size):
        chunk = items[start : start + size]
        for item in chunk:
            item.reset()
        outcomes: list[PreviewOutcome]
        try:
            outcomes = client.rename_previews([preview_request(i) for i in chunk])
        except (ApiError, UncertainOutcome) as exc:
            outcomes = [exc] * len(chunk)
        for item, outcome in zip(chunk, outcomes, strict=True):
            if isinstance(outcome, PreviewEnvelope):
                apply_preview(item, outcome)
            else:
                item.move_to("failed", str(outcome))
            if on_update is not None:
                on_update(item)


def apply_preview(item: RenameItem, preview: PreviewEnvelope) -> None:
    """Take the server proposal and add local destination checks."""
    item.preview = preview
    item.warnings = [w.message for w in item.preview.warnings]
    status = item.preview.status
    if status == "unchanged":
        item.move_to("unchanged", "Already correct; nothing to do.")
        return
    if status != "ready":
        item.move_to("blocked", "; ".join(blocker_messages(item.preview)) or status)
        return
    new = item.new_filename
    assert new is not None
    problem = destination_problem(new)
    if problem is not None:
        item.move_to("skipped", f"Invalid destination: {problem}.")
    elif destination_occupied(item.path, item.path.with_name(new)):
        item.move_to("skipped", "A file with the new name already exists.")
    else:
        item.move_to("ready", f"→ {new}")


def execute(
    client: VidexClient,
    item: RenameItem,
    monotonic: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Check, rename once, and report one approved item."""
    if item.state != "ready" or item.preview is None or item.preview.preview_token is None:
        return
    started = monotonic()
    try:
        check = client.rename_check(item.preview.preview_token)
    except ApiError as exc:
        if exc.code in ("preview_expired", "preview_stale"):
            item.move_to("paused", "Approval expired or the catalog changed; refresh the previews.")
        else:
            item.move_to("failed", exc.message)
        return
    except UncertainOutcome as exc:
        item.move_to("failed", f"Server unavailable; nothing renamed. {exc}")
        return
    deadline = started + (check.expires_at - check.checked_at).total_seconds()

    new = item.new_filename
    assert new is not None
    destination = item.path.with_name(new)
    if not item.hashed.snapshot.matches(item.path):
        item.move_to("skipped", "The local file changed or disappeared; collect it again.")
        return
    problem = destination_problem(new)
    if problem is not None or destination_occupied(item.path, destination):
        item.move_to("skipped", problem or "A file with the new name already exists.")
        return
    if monotonic() >= deadline:
        item.move_to("paused", "Approval expired; refresh the previews.")
        return
    try:
        rename_no_replace(item.path, destination)
    except OSError as exc:
        item.move_to("failed", f"Rename failed: {exc.strerror or exc}")
        return

    event_id = str(uuid.uuid4())
    item.renamed_to = destination
    item.pending = RenameReport(
        operation_id=event_id,
        event_id=event_id,
        execution_permit=check.execution_permit,
        completed_at=now(),
    )
    report_pending(client, item)


def report_pending(client: VidexClient, item: RenameItem) -> None:
    """Send (or resend) the in-memory report for a rename that already succeeded."""
    if item.pending is None:
        return
    try:
        client.rename_report(item.pending)
    except UncertainOutcome:
        item.move_to(
            "pending_report", "Renamed locally; catalog update pending. Use Retry catalog update."
        )
        return
    except ApiError as exc:
        if exc.retryable or exc.status in (401, 503):
            item.move_to(
                "pending_report", f"Renamed locally; catalog update pending. ({exc.message})"
            )
            return
        item.move_to(
            "report_rejected", f"Renamed locally, but the catalog refused the report: {exc.message}"
        )
        item.pending = None
        return
    item.move_to("reported", f"Renamed to {item.renamed_to.name if item.renamed_to else ''}")
    item.pending = None
    if item.renamed_to is not None:
        item.path = item.renamed_to


def run_batch(
    client: VidexClient,
    items: list[RenameItem],
    on_update: Callable[[RenameItem], None] | None = None,
) -> None:
    """Process approved items in order; stop at the first report that could not be recorded."""
    for item in items:
        if item.state != "ready":
            continue
        execute(client, item)
        if on_update is not None:
            on_update(item)
        if item.state == "pending_report":
            return
