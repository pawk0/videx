"""Move rejected files and duplicate copies to the system trash (docs/DESIGN.md "Removing
rejected files", "Removing duplicate copies").

Local only: the catalog keeps the file record, its assessment, and its history, and nothing is
reported to the server. Files go to the trash, never deleted permanently, and only when the
local copy is unchanged since it was hashed: after the catalog confirms a file is rejected, or
while another copy of the same bytes, also unchanged, stays.
"""

from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.lifecycle import SavedFile
from videx_contracts.api.resources import IdentificationRequest

# Moves one file to the system trash; False when the platform refused.
type Trash = Callable[[Path], bool]


@dataclass(slots=True)
class RejectedCheck:
    rejected: list[SavedFile] = field(default_factory=list[SavedFile])
    not_rejected: int = 0
    errors: list[str] = field(default_factory=list[str])


@dataclass(frozen=True, slots=True)
class Duplicate:
    """A listed copy to trash, and the identical copy that stays."""

    item: SavedFile
    kept: SavedFile


@dataclass(slots=True)
class DuplicateCheck:
    duplicates: list[Duplicate] = field(default_factory=list[Duplicate])
    linked: int = 0  # Copies left alone: hard links to the copy kept, taking no extra space.


@dataclass(slots=True)
class Trashed:
    moved: set[Path] = field(default_factory=set[Path])
    problems: list[str] = field(default_factory=list[str])


def find_rejected(
    client: VidexClient,
    items: Sequence[SavedFile],
    cancelled: Callable[[], bool] | None = None,
    emit: Callable[[object], None] | None = None,
) -> RejectedCheck:
    """Ask the catalog for each file's current assessment and keep the rejected ones.

    Files are looked up by fingerprint, up to ``client.batch_limit`` per request; after each
    request, emits the number of files checked so far. A file is judged only by the record it was
    saved as: when its bytes now belong to another record, or to none, it is an error.
    """
    check = RejectedCheck()
    size = client.batch_limit
    for start in range(0, len(items), size):
        if cancelled is not None and cancelled():
            break
        chunk = items[start : start + size]
        requests = [
            IdentificationRequest(fingerprint=i.hashed.fingerprint, filename=i.path.name)
            for i in chunk
        ]
        try:
            answers = client.identify_many(requests)
        except (ApiError, UncertainOutcome) as exc:
            check.errors.extend(f"{item.path.name}: {exc}" for item in chunk)
        else:
            for item, answer in zip(chunk, answers, strict=True):
                record = answer.exact_match
                if record is None or record.id != item.file_id:
                    check.errors.append(
                        f"{item.path.name}: the catalog no longer has it as file #{item.file_id}"
                    )
                elif record.assessment == "rejected":
                    check.rejected.append(item)
                else:
                    check.not_rejected += 1
        if emit is not None:
            emit(start + len(chunk))
    return check


def find_duplicates(
    listed: Sequence[SavedFile], selected: Collection[Path] | None = None
) -> DuplicateCheck:
    """The copies to trash among ``listed`` files with the same fingerprint.

    Only the ``selected`` paths are trashed (every listed file when None). Of each set of
    identical copies, the first one not selected stays, or the first one when all are selected.
    """
    groups: dict[tuple[str, str, int], list[SavedFile]] = {}
    for item in listed:
        fingerprint = item.hashed.fingerprint
        key = (fingerprint.hash_algorithm, fingerprint.full_hash, fingerprint.byte_size)
        groups.setdefault(key, []).append(item)
    check = DuplicateCheck()
    for group in groups.values():
        if len(group) < 2:
            continue
        chosen = [i for i in group if selected is None or i.path in selected]
        kept = next((i for i in group if i not in chosen), group[0])
        for item in chosen:
            if item is kept:
                continue
            if _same_file(item, kept):
                check.linked += 1
            else:
                check.duplicates.append(Duplicate(item, kept))
    return check


def _same_file(a: SavedFile, b: SavedFile) -> bool:
    """Whether two paths were one file on disk (hard links) when they were hashed."""
    first, second = a.hashed.snapshot, b.hashed.snapshot
    return (first.device, first.inode) == (second.device, second.inode)


def trash_all(
    items: Iterable[SavedFile], trash: Trash, emit: Callable[[object], None] | None = None
) -> Trashed:
    """Trash each confirmed file; after each, emits the number of files handled so far."""
    return _trash_each(((item, None) for item in items), trash, emit)


def trash_duplicates(
    duplicates: Iterable[Duplicate], trash: Trash, emit: Callable[[object], None] | None = None
) -> Trashed:
    """Trash each confirmed duplicate whose kept copy is still there unchanged; after each,
    emits the number of files handled so far."""
    return _trash_each(((d.item, d.kept) for d in duplicates), trash, emit)


def _trash_each(
    items: Iterable[tuple[SavedFile, SavedFile | None]],
    trash: Trash,
    emit: Callable[[object], None] | None,
) -> Trashed:
    result = Trashed()
    for index, (item, kept) in enumerate(items):
        problem = move_to_trash(item, trash, kept)
        if problem is None:
            result.moved.add(item.path)
        else:
            result.problems.append(f"{item.path.name}: {problem}")
        if emit is not None:
            emit(index + 1)
    return result


def move_to_trash(item: SavedFile, trash: Trash, kept: SavedFile | None = None) -> str | None:
    """Trash one file the user confirmed; returns why it was not moved, or None.

    With ``kept``, the file is a duplicate, moved only while that copy is unchanged too."""
    if not item.hashed.snapshot.matches(item.path):
        return "the local file changed or disappeared since it was collected"
    if kept is not None and not kept.hashed.snapshot.matches(kept.path):
        return f"the copy to keep, {kept.path}, changed or disappeared since it was collected"
    try:
        moved = trash(item.path)
    except OSError as exc:
        return str(exc.strerror or exc)
    return None if moved else "the system trash refused it"
