"""The collector's working list and the background steps run over it, without Qt.

Threading rule: the UI thread owns ``Batch.items`` and every object in it. Background work
gets plain values or copies (``CollectedFile.copy``) and returns results; only the UI thread
puts them back (``replace``, ``apply_refresh``, ``sync_renamed``), so no object is ever read
by one thread while another changes it.
"""

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from videx_collector.cache import HashCache
from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.collecting import (
    CollectedFile,
    CollectState,
    collect_one,
    expand_selection,
    resolve_review,
    save,
)
from videx_collector.renaming import RenameItem
from videx_collector.trashing import TrashItem
from videx_contracts.api.previews import CollectionOrigin, Resolution
from videx_contracts.api.resources import IdentificationResult
from videx_contracts.common import Fingerprint, TechnicalMetadata

type Emit = Callable[[object], None]
type Cancelled = Callable[[], bool]


# ---------------------------------------------------------------- progress messages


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
    sizes: list[int]
    ffprobe: str | None
    origins: list[CollectionOrigin]
    cache: HashCache | None = None
    verify: bool = False  # Read every file, even those the cache knows.

    @property
    def total(self) -> int:
        return sum(self.sizes)

    def bytes_to_read(self) -> list[int]:
        """Each file's size, or 0 when the cache already knows it unchanged."""
        if self.cache is None or self.verify:
            return list(self.sizes)
        cache = self.cache
        return [
            0 if cache.lookup(path) is not None else size
            for path, size in zip(self.paths, self.sizes, strict=True)
        ]


def collect_batch(client: VidexClient, job: CollectJob, emit: Emit, cancelled: Cancelled) -> None:
    """Collect each file in turn, emitting ``FileStarted``, ``BatchProgress``, ``Collected``.

    Progress counts only bytes actually read, so files known to the cache do not distort the
    rate and time-left estimate."""
    started = time.monotonic()
    total = sum(job.bytes_to_read())
    finished_bytes = 0
    for index, path in enumerate(job.paths):
        if cancelled():
            return
        emit(FileStarted(index, len(job.paths), path.name))

        def read(done: int, _total: int, base: int = finished_bytes) -> None:
            emit(BatchProgress(base + done, total, time.monotonic() - started))

        item = collect_one(
            client,
            path,
            job.ffprobe,
            progress=read,
            cancelled=cancelled,
            origins=job.origins,
            cache=job.cache,
            verify=job.verify,
        )
        emit(Collected(index, item))
        if not item.from_cache:
            finished_bytes += job.sizes[index]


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
    technical: TechnicalMetadata


@dataclass(frozen=True, slots=True)
class Refreshed:
    results: list[tuple[CollectedFile, IdentificationResult]]
    errors: list[str]


def refresh(
    client: VidexClient, targets: list[RefreshTarget], emit: Emit, cancelled: Cancelled
) -> Refreshed:
    """Identify each target again; emits the index about to be asked."""
    results: list[tuple[CollectedFile, IdentificationResult]] = []
    errors: list[str] = []
    for index, target in enumerate(targets):
        if cancelled():
            break
        emit(index)
        try:
            result = client.identify(target.fingerprint, target.filename, target.technical)
        except (ApiError, UncertainOutcome) as exc:
            errors.append(f"{target.filename}: {exc}")
            continue
        results.append((target.item, result))
    return Refreshed(results, errors)


# ---------------------------------------------------------------- the working list


class Batch:
    """The files selected in this session and what is known about each."""

    def __init__(self) -> None:
        self.items: list[CollectedFile] = []

    # ------------------------------------------------------------ selection

    def add(self, paths: Iterable[Path], include_subfolders: bool) -> None:
        known = {i.path for i in self.items}
        for path in expand_selection(paths, include_subfolders):
            if path not in known:
                known.add(path)
                self.items.append(CollectedFile(path))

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
        for rename in renamed:
            if rename.renamed_to is None:
                continue
            for item in self.items:
                record = item.saved_record
                if record is not None and record == (rename.file_id, rename.hashed):
                    item.path = rename.renamed_to
                    item.message = f"Renamed to {rename.renamed_to.name}"

    # ------------------------------------------------------------ inputs for actions

    def collect_job(
        self,
        ffprobe: str | None,
        origins: list[CollectionOrigin],
        cache: HashCache | None = None,
        verify: bool = False,
    ) -> tuple[list[CollectedFile], CollectJob]:
        """The rows still to collect, and the job for them (``Collected.index`` is the row)."""
        targets = [i for i in self.items if i.collectable]
        sizes: list[int] = []
        for item in targets:
            try:
                sizes.append(item.path.stat().st_size)
            except OSError:
                sizes.append(0)
        return targets, CollectJob(
            [i.path for i in targets], sizes, ffprobe, origins, cache, verify
        )

    def refresh_targets(self) -> list[RefreshTarget]:
        return [
            RefreshTarget(i, i.hashed.fingerprint, i.path.name, i.inspection.technical)
            for i in self.items
            if i.hashed is not None and i.inspection is not None
        ]

    def rename_items(
        self, selection: list[CollectedFile], mode: Literal["normal", "restore"] = "normal"
    ) -> list[RenameItem]:
        """Saved files among the selection (all files when nothing is selected)."""
        out: list[RenameItem] = []
        for item in selection or self.items:
            if (record := item.saved_record) is not None:
                out.append(RenameItem(item.path, record[0], record[1], mode))
        return out

    def trash_candidates(self, selection: list[CollectedFile]) -> list[TrashItem]:
        """Saved files among the selection (all files when nothing is selected)."""
        return [
            TrashItem(item.path, record[0], record[1])
            for item in selection or self.items
            if (record := item.saved_record) is not None
        ]

    # ------------------------------------------------------------ summaries

    def counts(self) -> dict[CollectState, int]:
        counts: dict[CollectState, int] = {}
        for item in self.items:
            counts[item.state] = counts.get(item.state, 0) + 1
        return counts

    @property
    def unconfirmed(self) -> int:
        return sum(1 for i in self.items if i.state == "uncertain")
