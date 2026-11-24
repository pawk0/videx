"""Move rejected files to the system trash (docs/DESIGN.md "Removing rejected files").

Local only: the catalog keeps the file record, its rejected assessment, and its history, and
nothing is reported to the server. Files go to the trash, never deleted permanently, and only
after the catalog confirms they are rejected and the local copy is unchanged since it was hashed.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.hashing import HashResult

# Moves one file to the system trash; False when the platform refused.
type Trash = Callable[[Path], bool]


@dataclass(slots=True)
class TrashItem:
    path: Path
    file_id: int
    hashed: HashResult


@dataclass(slots=True)
class RejectedCheck:
    rejected: list[TrashItem] = field(default_factory=list[TrashItem])
    not_rejected: int = 0
    errors: list[str] = field(default_factory=list[str])


def find_rejected(
    client: VidexClient,
    items: Iterable[TrashItem],
    cancelled: Callable[[], bool] | None = None,
) -> RejectedCheck:
    """Ask the catalog for each file's current assessment and keep the rejected ones."""
    check = RejectedCheck()
    for item in items:
        if cancelled is not None and cancelled():
            break
        try:
            detail = client.file(item.file_id)
        except (ApiError, UncertainOutcome) as exc:
            check.errors.append(f"{item.path.name}: {exc}")
            continue
        if detail.assessment == "rejected":
            check.rejected.append(item)
        else:
            check.not_rejected += 1
    return check


def move_to_trash(item: TrashItem, trash: Trash) -> str | None:
    """Trash one file the user confirmed; returns why it was not moved, or None."""
    if not item.hashed.snapshot.matches(item.path):
        return "the local file changed or disappeared since it was collected"
    try:
        moved = trash(item.path)
    except OSError as exc:
        return str(exc.strerror or exc)
    return None if moved else "the system trash refused it"
