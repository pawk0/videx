"""Move rejected files to the system trash (docs/DESIGN.md "Removing rejected files").

Local only: the catalog keeps the file record, its rejected assessment, and its history, and
nothing is reported to the server. Files go to the trash, never deleted permanently, and only
after the catalog confirms they are rejected and the local copy is unchanged since it was hashed.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.lifecycle import SavedFile

# Moves one file to the system trash; False when the platform refused.
type Trash = Callable[[Path], bool]


@dataclass(slots=True)
class RejectedCheck:
    rejected: list[SavedFile] = field(default_factory=list[SavedFile])
    not_rejected: int = 0
    errors: list[str] = field(default_factory=list[str])


@dataclass(slots=True)
class Trashed:
    moved: set[Path] = field(default_factory=set[Path])
    problems: list[str] = field(default_factory=list[str])


def find_rejected(
    client: VidexClient,
    items: Iterable[SavedFile],
    cancelled: Callable[[], bool] | None = None,
    emit: Callable[[object], None] | None = None,
) -> RejectedCheck:
    """Ask the catalog for each file's current assessment and keep the rejected ones.

    After each file, emits the number of files checked so far.
    """
    check = RejectedCheck()
    for index, item in enumerate(items):
        if cancelled is not None and cancelled():
            break
        try:
            detail = client.file(item.file_id)
        except (ApiError, UncertainOutcome) as exc:
            check.errors.append(f"{item.path.name}: {exc}")
        else:
            if detail.assessment == "rejected":
                check.rejected.append(item)
            else:
                check.not_rejected += 1
        if emit is not None:
            emit(index + 1)
    return check


def trash_all(
    items: Iterable[SavedFile], trash: Trash, emit: Callable[[object], None] | None = None
) -> Trashed:
    """Trash each confirmed file; after each, emits the number of files handled so far."""
    result = Trashed()
    for index, item in enumerate(items):
        problem = move_to_trash(item, trash)
        if problem is None:
            result.moved.add(item.path)
        else:
            result.problems.append(f"{item.path.name}: {problem}")
        if emit is not None:
            emit(index + 1)
    return result


def move_to_trash(item: SavedFile, trash: Trash) -> str | None:
    """Trash one file the user confirmed; returns why it was not moved, or None."""
    if not item.hashed.snapshot.matches(item.path):
        return "the local file changed or disappeared since it was collected"
    try:
        moved = trash(item.path)
    except OSError as exc:
        return str(exc.strerror or exc)
    return None if moved else "the system trash refused it"
