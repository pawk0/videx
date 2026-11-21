"""Check, rename, and report sequence with local destination checks (docs/API.md section 8).

Per file: the server check issues an execution permit; the collector re-verifies the local
snapshot, destination, and approval deadline; renames once without overwriting; then reports.
If the report fails, the batch stops and the report stays in memory for retry, never
repeating or undoing the local rename.
"""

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

from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.hashing import HashResult
from videx_contracts.api.previews import PreviewEnvelope, RenamePreviewRequest, RenameReport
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
        return not os.path.samefile(source, destination)
    except OSError:
        return True


def rename_no_replace(source: Path, destination: Path) -> None:
    """Rename without ever overwriting an existing destination."""
    if destination_occupied(source, destination):
        raise FileExistsError(errno.EEXIST, "destination exists", str(destination))
    if os.name == "nt":
        os.rename(source, destination)  # Windows refuses to replace an existing file.
        return
    try:
        os.link(source, destination)  # Fails atomically when the destination exists.
    except FileExistsError:
        raise
    except OSError:
        # Filesystems without hard links: the check above leaves a small accepted race.
        os.rename(source, destination)
        return
    os.unlink(source)


@dataclass
class RenameItem:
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

    @property
    def new_filename(self) -> str | None:
        if self.preview is None:
            return None
        value = self.preview.proposal.get("new_filename")
        return value if isinstance(value, str) else None


def preview_item(client: VidexClient, item: RenameItem) -> None:
    """Fetch the server proposal and add local destination checks."""
    request = RenamePreviewRequest(
        mode=item.mode,
        file_id=item.file_id,
        fingerprint=item.hashed.fingerprint,
        current_filename=item.path.name,
        restore_filename=item.restore_filename,
    )
    item.preview = client.rename_preview(request)
    item.warnings = [w.message for w in item.preview.warnings]
    status = item.preview.status
    if status == "unchanged":
        item.state, item.message = "unchanged", "Already correct; nothing to do."
        return
    if status != "ready":
        blockers = item.preview.proposal.get("blockers")
        texts: list[str] = []
        if isinstance(blockers, list):
            for blocker in blockers:
                if isinstance(blocker, dict):
                    texts.append(str(blocker.get("message", blocker.get("code", ""))))
        item.state, item.message = "blocked", "; ".join(texts) or status
        return
    new = item.new_filename
    assert new is not None
    problem = destination_problem(new)
    if problem is not None:
        item.state, item.message = "skipped", f"Invalid destination: {problem}."
    elif destination_occupied(item.path, item.path.with_name(new)):
        item.state, item.message = "skipped", "A file with the new name already exists."
    else:
        item.state, item.message = "ready", f"→ {new}"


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
            item.state, item.message = (
                "paused",
                "Approval expired or the catalog changed; preview again.",
            )
        else:
            item.state, item.message = "failed", exc.message
        return
    except UncertainOutcome as exc:
        item.state, item.message = "failed", f"Server unavailable; nothing renamed. {exc}"
        return
    deadline = started + (check.expires_at - check.checked_at).total_seconds()

    new = item.new_filename
    assert new is not None
    destination = item.path.with_name(new)
    if not item.hashed.snapshot.matches(item.path):
        item.state, item.message = (
            "skipped",
            "The local file changed or disappeared; collect it again.",
        )
        return
    problem = destination_problem(new)
    if problem is not None or destination_occupied(item.path, destination):
        item.state, item.message = "skipped", problem or "A file with the new name already exists."
        return
    if monotonic() >= deadline:
        item.state, item.message = "paused", "Approval expired; preview again."
        return
    try:
        rename_no_replace(item.path, destination)
    except OSError as exc:
        item.state, item.message = "failed", f"Rename failed: {exc.strerror or exc}"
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
        item.state = "pending_report"
        item.message = "Renamed locally; catalog update pending. Retry the report."
        return
    except ApiError as exc:
        if exc.retryable or exc.status in (401, 503):
            item.state = "pending_report"
            item.message = f"Renamed locally; catalog update pending ({exc.message})."
            return
        item.state = "report_rejected"
        item.message = f"Renamed locally, but the catalog refused the report: {exc.message}"
        item.pending = None
        return
    item.state, item.message, item.pending = (
        "reported",
        f"Renamed to {item.renamed_to.name if item.renamed_to else ''}",
        None,
    )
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
