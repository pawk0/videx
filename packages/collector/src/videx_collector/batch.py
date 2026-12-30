"""The collector's working list and the background steps run over it, without Qt.

Threading rule: the UI thread owns ``Batch.items`` and every object in it. Background work
gets plain values or copies (``CollectedFile.copy``) and returns results; only the UI thread
puts them back (``replace``, ``apply_refresh``, ``sync_renamed``), so no object is ever read
by one thread while another changes it.

``Batch`` never looks at files, since a slow or sleeping disk would freeze the window. What has
to is a background step (``collecting.select``, ``collect_batch``, ``unchanged_copies``).
"""

import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from videx_collector.cache import HashCache
from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.collecting import (
    CollectedFile,
    CollectState,
    Selection,
    misnamed,
    prepare,
    ready,
    resolve_review,
    save,
    submit_many,
)
from videx_collector.hashing import LocalSnapshot
from videx_collector.lifecycle import SavedFile
from videx_collector.renaming import RenameItem
from videx_collector.trashing import DuplicateCheck, find_duplicates
from videx_contracts.api.previews import CollectionOrigin, Resolution
from videx_contracts.api.resources import IdentificationRequest, IdentificationResult
from videx_contracts.common import Fingerprint

type Emit = Callable[[object], None]
type Cancelled = Callable[[], bool]


# ---------------------------------------------------------------- progress messages

# Checking a file can take microseconds: reporting each one would flood the UI thread.
CHECKING_INTERVAL = 0.1  # Seconds between two ``FileChecking``.


@dataclass(frozen=True, slots=True)
class FileChecking:
    """File ``index`` is being checked for whether it has to be read, before any is collected."""

    index: int
    total: int


@dataclass(frozen=True, slots=True)
class FileStarted:
    index: int
    total: int
    name: str


@dataclass(frozen=True, slots=True)
class BatchProgress:
    done: int
    total: int
    elapsed: float


@dataclass(frozen=True, slots=True)
class Collected:
    """File ``index`` of the job finished collecting; ``item`` replaces its row."""

    index: int
    item: CollectedFile


# ---------------------------------------------------------------- background steps


@dataclass(frozen=True, slots=True)
class CollectJob:
    """Everything a collection run needs, as values: the worker never touches the list."""

    paths: list[Path]
    ffprobe: str | None
    origins: list[CollectionOrigin]
    cache: HashCache | None = None
    verify: bool = False  # Read every file, even those the cache knows.
    read_again: frozenset[int] = frozenset()  # Indexes of files to read even if known.
    # Read the known files last read under an older read version, to run the checks that
    # need a full read.
    read_outdated: bool = False

    def must_read(self, index: int) -> bool:
        """Read this file even if the cache knows it."""
        return self.verify or index in self.read_again

    def _reads(self, index: int, path: Path) -> bool:
        """Whether the file is read: the cache does not know it unchanged, it must be read
        anyway, or (with ``read_outdated``) its last read was under an older read version. A
        ``misnamed`` file never is."""
        if misnamed(path):
            return False
        if self.cache is None or self.must_read(index):
            return True
        cached = self.cache.lookup(path)
        return cached is None or (self.read_outdated and not cached.full_read_current)

    def bytes_to_read(
        self, cancelled: Cancelled = lambda: False, emit: Emit = lambda _: None
    ) -> list[int]:
        """Each file's size, or 0 when it is not read or its size is unknown. This checks every
        file on disk, emitting ``FileChecking`` for the first and then at most one every
        ``CHECKING_INTERVAL``; those left once ``cancelled`` count as 0."""
        sizes = [0] * len(self.paths)
        next_report = time.monotonic()
        for index, path in enumerate(self.paths):
            if cancelled():
                break
            now = time.monotonic()
            if now >= next_report:
                emit(FileChecking(index, len(self.paths)))
                next_report = now + CHECKING_INTERVAL
            if self._reads(index, path):
                sizes[index] = _size(path)
        return sizes


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def collect_batch(client: VidexClient, job: CollectJob, emit: Emit, cancelled: Cancelled) -> None:
    """Collect each file in turn, emitting ``FileStarted``, ``BatchProgress``, ``Collected``.
    Which files have to be read is checked for all of them first, emitting ``FileChecking``.

    Prepared files are sent to the server together (``submit_many``): the group goes out when it
    is full, before a file that has to be read (so waiting results are not held up by a long
    read), and at the end. ``Collected`` for a file therefore comes when its group is sent.
    Cancelling stops before the next file; files already prepared are still sent.

    Progress counts only bytes actually read, and time only from the end of the check, so
    neither files known to the cache nor a slow check distort the rate and time-left estimate."""
    to_read = job.bytes_to_read(cancelled, emit)
    total = sum(to_read)
    started = time.monotonic()  # Not before the check, which reads nothing.
    finished_bytes = 0
    pending: list[tuple[int, CollectedFile]] = []

    def send() -> None:
        submit_many(client, [item for _, item in pending], job.origins)
        for index, item in pending:
            emit(Collected(index, item))
        pending.clear()

    for index, path in enumerate(job.paths):
        if cancelled():
            break
        if pending and to_read[index] > 0:
            send()
        emit(FileStarted(index, len(job.paths), path.name))

        def read(done: int, _total: int, base: int = finished_bytes) -> None:
            emit(BatchProgress(base + done, total, time.monotonic() - started))

        item = prepare(
            path,
            job.ffprobe,
            read,
            cancelled,
            job.cache,
            job.must_read(index),
            job.read_outdated,
        )
        if ready(item):
            pending.append((index, item))
            if len(pending) >= client.batch_limit:
                send()
        else:
            emit(Collected(index, item))
        finished_bytes += to_read[index]
    if pending:
        send()


def retry(
    client: VidexClient, item: CollectedFile, resolutions: list[Resolution] | None
) -> CollectedFile:
    """Resend an unconfirmed save unchanged, or commit reviewed choices. Pass a copy."""
    if resolutions is None:
        save(client, item)  # Same command and operation ID.
    else:
        resolve_review(client, item, resolutions)
    return item


@dataclass(frozen=True, slots=True)
class RefreshTarget:
    """What the server needs to identify a file again; ``item`` is only for applying it."""

    item: CollectedFile
    fingerprint: Fingerprint
    filename: str


@dataclass(frozen=True, slots=True)
class Refreshed:
    results: list[tuple[CollectedFile, IdentificationResult]]
    errors: list[str]


def refresh(
    client: VidexClient, targets: list[RefreshTarget], emit: Emit, cancelled: Cancelled
) -> Refreshed:
    """Identify each target again, up to ``client.batch_limit`` per request; after each request,
    emits the index of the last target it answered."""
    results: list[tuple[CollectedFile, IdentificationResult]] = []
    errors: list[str] = []
    size = client.batch_limit
    for start in range(0, len(targets), size):
        if cancelled():
            break
        chunk = targets[start : start + size]
        requests = [
            IdentificationRequest(fingerprint=t.fingerprint, filename=t.filename) for t in chunk
        ]
        try:
            answers = client.identify_many(requests)
        except (ApiError, UncertainOutcome) as exc:
            errors.extend(f"{target.filename}: {exc}" for target in chunk)
        else:
            results.extend(zip((t.item for t in chunk), answers, strict=True))
        emit(start + len(chunk) - 1)
    return Refreshed(results, errors)


@dataclass(frozen=True, slots=True)
class ListedCopy:
    """A listed file that was catalog file ``file_id`` when it was hashed."""

    file_id: int
    path: Path
    snapshot: LocalSnapshot


def unchanged_copies(copies: Iterable[ListedCopy], cancelled: Cancelled) -> dict[int, Path]:
    """The first copy of each catalog file that is still as it was when it was hashed."""
    unchanged: dict[int, Path] = {}
    for copy in copies:
        if cancelled():
            break
        if copy.file_id not in unchanged and copy.snapshot.matches(copy.path):
            unchanged[copy.file_id] = copy.path
    return unchanged


# ---------------------------------------------------------------- the working list


@dataclass(frozen=True, slots=True)
class Added:
    """The outcome of ``Batch.add``."""

    added: int
    already_listed: int
    selection: Selection


class Batch:
    """The files selected in this session and what is known about each."""

    def __init__(self) -> None:
        self.items: list[CollectedFile] = []

    # ------------------------------------------------------------ selection

    def add(self, selection: Selection) -> Added:
        """Add the selected files not listed yet; says what was added and left out."""
        known = {i.path for i in self.items}
        added = 0
        for path in selection.files:
            if path not in known:
                known.add(path)
                self.items.append(CollectedFile(path))
                added += 1
        return Added(added, len(selection.files) - added, selection)

    def read_again(self, selected: Iterable[CollectedFile]) -> list[CollectedFile]:
        """Put a fresh item, to be read even if the cache knows it, in the row of each selected
        file that can be read again; returns the new items."""
        wanted = {id(i) for i in selected if i.can_read_again}
        fresh: list[CollectedFile] = []
        for index, item in enumerate(self.items):
            if id(item) in wanted:
                self.items[index] = CollectedFile(item.path, read_again=True)
                fresh.append(self.items[index])
        return fresh

    def clear(self) -> None:
        self.items = []

    def remove(self, selected: Iterable[CollectedFile]) -> None:
        drop = {id(i) for i in selected}
        self.items = [i for i in self.items if id(i) not in drop]

    def drop_paths(self, paths: set[Path]) -> None:
        self.items = [i for i in self.items if i.path not in paths]

    # ------------------------------------------------------------ applying results

    def replace(self, original: CollectedFile, updated: CollectedFile) -> None:
        """Put a background result in the row of the item it was made from."""
        for index, item in enumerate(self.items):
            if item is original:
                self.items[index] = updated
                return

    def apply_refresh(self, refreshed: Refreshed) -> None:
        for item, result in refreshed.results:
            item.identification = result

    def sync_renamed(self, renamed: Iterable[RenameItem]) -> None:
        """Follow files the rename dialog moved, so later actions use their new paths."""
        # By catalog file, so each listed file is compared only with renames of its own copies:
        # comparing every pair froze the window for seconds after a long rename.
        moved: dict[int, list[tuple[RenameItem, Path]]] = {}
        for rename in renamed:
            if rename.renamed_to is not None:
                moved.setdefault(rename.file_id, []).append((rename, rename.renamed_to))
        for item in self.items:
            record = item.saved_record
            if record is None:
                continue
            for rename, path in moved.get(record.file_id, []):
                if rename.renames(record):
                    item.path = path
                    item.message = f"Renamed to {path.name}"

    # ------------------------------------------------------------ inputs for actions

    def collect_job(
        self,
        ffprobe: str | None,
        origins: list[CollectionOrigin],
        cache: HashCache | None = None,
        verify: bool = False,
        only: list[CollectedFile] | None = None,
        read_outdated: bool = False,
    ) -> tuple[list[CollectedFile], CollectJob]:
        """The rows still to collect (among ``only``, when given), and the job for them
        (``Collected.index`` is the row)."""
        targets = [i for i in (self.items if only is None else only) if i.collectable]
        read_again = frozenset(n for n, item in enumerate(targets) if item.read_again)
        return targets, CollectJob(
            [i.path for i in targets],
            ffprobe,
            origins,
            cache,
            verify,
            read_again,
            read_outdated,
        )

    def refresh_targets(self) -> list[RefreshTarget]:
        return [
            RefreshTarget(i, i.hashed.fingerprint, i.path.name)
            for i in self.items
            if i.hashed is not None
        ]

    def rename_items(
        self, selection: list[CollectedFile], mode: Literal["normal", "restore"] = "normal"
    ) -> list[RenameItem]:
        """Saved files among the selection (all files when nothing is selected)."""
        return [RenameItem.of(saved, mode) for saved in self.saved_files(selection)]

    def saved_files(self, selection: list[CollectedFile]) -> list[SavedFile]:
        """Saved files among the selection (all files when nothing is selected)."""
        return [
            record for item in selection or self.items if (record := item.saved_record) is not None
        ]

    def duplicates(self, selection: list[CollectedFile]) -> DuplicateCheck:
        """Saved copies among the selection (all files when nothing is selected) whose bytes
        another saved file in the list has too, and the copy that stays for each."""
        chosen = {item.path for item in selection} if selection else None
        return find_duplicates(self.saved_files([]), chosen)

    def listed_copies(self, file_ids: Collection[int]) -> list[ListedCopy]:
        """The listed copies of these catalog files, in list order. They may have changed since
        they were hashed: ``unchanged_copies`` checks that."""
        return [
            ListedCopy(file_id, item.path, item.hashed.snapshot)
            for item in self.items
            if (file_id := item.catalog_file_id) in file_ids
            and file_id is not None
            and item.hashed is not None
        ]

    # ------------------------------------------------------------ summaries

    def counts(self) -> dict[CollectState, int]:
        counts: dict[CollectState, int] = {}
        for item in self.items:
            counts[item.state] = counts.get(item.state, 0) + 1
        return counts
