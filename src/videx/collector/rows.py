"""The files in the collector's list, each in one of a few states, and the work that moves them.

Work runs in the background on values it is given and hands back new states; only the window
assigns them to its rows, so no row is ever shared between threads.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from videx.collector.cache import HashCache, Known
from videx.collector.client import Client, ServerError
from videx.collector.disk import destination_problem, rename_no_replace
from videx.collector.media import CancelledError, MediaError, Snapshot, fingerprint, inspect
from videx.tags import tag_status
from videx.wire import (
    MAX_BATCH,
    Collected,
    CollectItem,
    Fingerprint,
    RenameBlocked,
    RenamePlan,
    RenameReady,
    RenameReport,
    Technical,
)


@dataclass(frozen=True, slots=True)
class Local:
    """A file as read on this computer, and how to tell later that it has not changed."""

    fingerprint: Fingerprint
    snapshot: Snapshot
    technical: Technical
    warnings: list[str]
    cached: bool  # From the hash cache: the file was not read again.


@dataclass(frozen=True, slots=True)
class Waiting:
    """Not collected yet, or collecting stopped before it was."""

    note: str = ""


@dataclass(frozen=True, slots=True)
class Failed:
    message: str


@dataclass(frozen=True, slots=True)
class Saved:
    local: Local
    entry: Collected
    note: str = ""


@dataclass(frozen=True, slots=True)
class Unreported:
    """Renamed here, but the catalog has not recorded it yet; retrying sends the report again."""

    saved: Saved
    report: RenameReport
    problem: str


type State = Waiting | Failed | Saved | Unreported


@dataclass(slots=True)
class Row:
    path: Path
    state: State = Waiting()


@dataclass(frozen=True, slots=True)
class Reading:
    """Progress through one file's bytes."""

    index: int
    done: int
    total: int


@dataclass(frozen=True, slots=True)
class Changed:
    index: int
    state: State
    path: Path | None = None  # Its new path, after a rename.


type Progress = Reading | Changed
type Emit = Callable[[Progress], None]


@dataclass(frozen=True, slots=True)
class Reader:
    """How files are read: ffprobe's path (empty: from PATH) and the hash cache, if any."""

    ffprobe: str
    cache: HashCache | None
    cancelled: Callable[[], bool]

    def read(self, path: Path, progress: Callable[[int, int], None]) -> Local:
        try:
            snapshot = Snapshot.of(path)
        except OSError as error:
            raise MediaError(f"it could not be read: {error.strerror or error}") from error
        known = self.cache.lookup(path, snapshot) if self.cache else None
        cached = known is not None
        if known is None:
            started = time.time_ns()
            found, snapshot = fingerprint(path, progress, self.cancelled)
            known = Known(found, started, None)
        inspection, failure = known.inspection, ""
        if inspection is None:
            try:
                inspection = inspect(path, self.ffprobe)
            except MediaError as error:
                failure = f"It was not inspected: {error}."
        if not snapshot.matches(path):
            raise MediaError("it changed while it was read; try again")
        if self.cache and (not cached or inspection is not known.inspection):
            self.cache.store(path, snapshot, replace(known, inspection=inspection))
        technical, warnings = inspection or (Technical(), [failure])
        return Local(known.fingerprint, snapshot, technical, warnings, cached)


def _progress(emit: Emit, index: int) -> Callable[[int, int], None]:
    return lambda done, total: emit(Reading(index, done, total))


def collect(
    client: Client, jobs: list[tuple[int, Path]], origin: str, reader: Reader, emit: Emit
) -> None:
    """Read each file and save it in the catalog, a batch at a time."""
    batch: list[tuple[int, Path, Local]] = []
    for index, path in jobs:
        if reader.cancelled():
            break
        try:
            batch.append((index, path, reader.read(path, _progress(emit, index))))
        except CancelledError:
            break
        except MediaError as error:
            emit(Changed(index, Failed(f"Not collected: {error}.")))
        if len(batch) == MAX_BATCH:
            _save(client, batch, origin.strip() or None, emit)
            batch = []
    _save(client, batch, origin.strip() or None, emit)


def _save(
    client: Client, batch: list[tuple[int, Path, Local]], origin: str | None, emit: Emit
) -> None:
    if not batch:
        return
    items = [
        CollectItem(fingerprint=local.fingerprint, filename=path.name, technical=local.technical)
        for _, path, local in batch
    ]
    try:
        entries = client.collect(items, origin)
    except ServerError as error:
        for index, _, _ in batch:
            emit(Changed(index, Failed(f"Not saved: {error}")))
        return
    for (index, _, local), entry in zip(batch, entries, strict=True):
        emit(Changed(index, Saved(local, entry)))


def refresh(client: Client, saved: list[tuple[int, Saved]], emit: Emit) -> None:
    """Catch up with assessments and video assignments made in the catalog since collecting."""
    for start in range(0, len(saved), MAX_BATCH):
        chunk = saved[start : start + MAX_BATCH]
        infos = {i.id: i for i in client.files([s.entry.file_id for _, s in chunk])}
        for index, state in chunk:
            info = infos.get(state.entry.file_id)
            if info is None:
                emit(
                    Changed(
                        index, Waiting("The catalog no longer has this file; collect it again.")
                    )
                )
                continue
            entry = state.entry.model_copy(
                update={"video_id": info.video_id, "assessment": info.assessment}
            )
            emit(Changed(index, replace(state, entry=entry)))


def plan(client: Client, path: Path, saved: Saved) -> RenamePlan:
    """The catalog's proposed name, refused here too when this computer cannot use it."""
    proposal = client.rename_plan(saved.local.fingerprint, path.name)
    if isinstance(proposal, RenameReady) and (
        problem := destination_problem(path, proposal.new_filename)
    ):
        return RenameBlocked(reasons=[f"The new name cannot be used: {problem}."])
    return proposal


def rename(client: Client, index: int, path: Path, saved: Saved, name: str) -> Changed:
    """Rename the file once, without overwriting anything, then tell the catalog."""
    problem = destination_problem(path, name)
    if not saved.local.snapshot.matches(path):
        problem = "the file changed or moved since it was collected; collect it again"
    if problem is None:
        try:
            rename_no_replace(path, path.with_name(name))
        except OSError as error:
            problem = str(error.strerror or error)
    if problem is not None:
        return Changed(index, replace(saved, note=f"Not renamed: {problem}."))
    report = RenameReport(
        event_id=str(uuid.uuid4()),
        fingerprint=saved.local.fingerprint,
        previous_filename=path.name,
        new_filename=name,
        completed_at=datetime.now(UTC),
    )
    return Changed(index, send(client, Unreported(saved, report, "")), path.with_name(name))


def send(client: Client, pending: Unreported) -> Saved | Unreported:
    try:
        client.report(pending.report)
    except ServerError as error:
        return replace(pending, problem=str(error))
    return replace(pending.saved, note=f"Renamed from {pending.report.previous_filename}")


# ---------------------------------------------------------------- shown in the window


def _status(row: Row) -> str:
    match row.state:
        case Waiting(note=note):
            return note or "Waiting"
        case Failed(message=message):
            return message
        case Saved(local=local, entry=entry, note=note):
            said = "Added to the catalog" if entry.created else "Already in the catalog"
            said += " (not read again)" if local.cached else ""
            return " · ".join([note or said, *local.warnings, *entry.warnings])
        case Unreported(problem=problem):
            return (
                f"Renamed here; the catalog has not recorded it yet ({problem}). Collect retries."
            )


def describe(row: Row) -> tuple[str, str, str]:
    """The row's status, its catalog record, and what the tag in its name says."""
    match row.state:
        case Saved(local=local, entry=entry) | Unreported(saved=Saved(local=local, entry=entry)):
            video = f"v{entry.video_id}" if entry.video_id else "unidentified"
            tag = tag_status(row.path.name, entry.video_id, local.fingerprint.full_hash)
            record = f"#{entry.file_id} · {video} · {entry.assessment.replace('_', ' ')}"
            return _status(row), record, tag
        case _:
            return _status(row), "", ""


def rejected(row: Row) -> bool:
    return isinstance(row.state, Saved) and row.state.entry.assessment == "rejected"


def size(value: int) -> str:
    return f"{value / 1024**3:.2f} GiB" if value >= 1024**3 else f"{value / 1024**2:.1f} MiB"
