"""Per-file collection: hash, inspect, identify, save (docs/DESIGN.md "Identification
workflow"). One failure never stops the rest of a batch; a lost response is retried with the
same command and operation ID.

With a ``HashCache``, a file unchanged since it was last collected on this computer is not read
again: its fingerprint and inspection come from the cache. ``verify`` reads every file anyway.

Collecting has a local part (``prepare``: inspect and hash) and a server part (``submit_many``:
identify and save). The server part sends several prepared files per request, but each file
keeps its own command, so its outcome and any retry are its own.

Preparing also runs the checks for detected issues (``videx_collector.detection``): the read
checks, which are the zero-block check while hashing and the checks for skipped and repeated
segments (the timeline) at the same time, and the probe checks with the inspection before both.
A file whose fingerprint came from the cache was not read, so its read checks ran only if the
cache remembers the zero-block check and the timeline from a read under the current read version.
"""

import dataclasses
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import JsonValue, TypeAdapter

from videx_collector.cache import CachedFile, CacheError, HashCache
from videx_collector.client import (
    ApiError,
    SaveOutcome,
    UncertainOutcome,
    VidexClient,
    new_operation_id,
)
from videx_collector.detection import Timeline, detection_set
from videx_collector.hashing import (
    FileChangedError,
    HashCancelled,
    HashError,
    HashResult,
    LocalSnapshot,
    hash_file,
)
from videx_collector.inspection import (
    MISNAMED_EXTENSIONS,
    UNKNOWN,
    Inspection,
    InspectionError,
    ScanCancelled,
    UnreadableFile,
    extension_warning,
    inspect,
    misnamed_message,
    scan_timeline,
)
from videx_collector.lifecycle import Lifecycle, SavedFile
from videx_contracts.api.previews import (
    CollectionInput,
    CollectionOrigin,
    CollectionResult,
    CollectionSave,
    Conflict,
    Resolution,
)
from videx_contracts.api.resources import IdentificationRequest, IdentificationResult
from videx_contracts.detections import DetectionInput, DetectionSet, describe, display_order

VIDEO_EXTENSIONS = frozenset(
    {
        ".mkv", ".mp4", ".m4v", ".mov", ".webm", ".avi", ".wmv", ".flv", ".ts", ".m2ts",
        ".mts", ".mpg", ".mpeg", ".vob", ".ogv", ".3gp", ".rmvb", ".asf", ".divx",
    }
)  # fmt: skip

type CollectState = Literal["queued", "saved", "review", "merge_required", "uncertain", "failed"]

# Outcomes of sending a collection command (``save``).
_SAVE_OUTCOMES: frozenset[CollectState] = frozenset(
    {"saved", "review", "merge_required", "uncertain", "failed"}
)
# The only state changes an item makes in place. A failed or merge_required item is collected
# again as a new item (from "queued"), so a merge done in the catalog meanwhile is picked up;
# "saved" is final for this session.
TRANSITIONS: dict[CollectState, frozenset[CollectState]] = {
    "queued": _SAVE_OUTCOMES | frozenset[CollectState]({"queued"}),
    "uncertain": _SAVE_OUTCOMES,
    "review": _SAVE_OUTCOMES,
    "failed": frozenset(),
    "saved": frozenset(),
    "merge_required": frozenset(),
}
COLLECTABLE: frozenset[CollectState] = frozenset({"queued", "failed", "merge_required"})
RETRYABLE: frozenset[CollectState] = frozenset({"review", "uncertain"})


_CONFLICTS: TypeAdapter[list[Conflict]] = TypeAdapter(list[Conflict])


@dataclass
class CollectedFile(Lifecycle[CollectState]):
    TRANSITIONS = TRANSITIONS
    NOUN = "item"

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
    from_cache: bool = False  # The fingerprint came from the local cache, not a fresh read.
    # From the cache, but inspected now: the cached inspection was missing or outdated, or its
    # checks had not finished.
    inspected_again: bool = False
    detections: DetectionSet | None = None  # What the checks found; sent with the save.
    # From the cache, and a check that needs a full read has not run under this detector
    # version, or did not finish: reading the file again would complete its detected issues.
    needs_read: bool = False
    read_again: bool = False  # Read the file even if the cache knows it ("Read again").

    @property
    def collection(self) -> CollectionInput | None:
        return None if self.command is None else self.command.collection()

    @property
    def collectable(self) -> bool:
        """Collect (hash and save) this file: never tried, or the last try failed."""
        return self.state in COLLECTABLE

    @property
    def can_read_again(self) -> bool:
        """Collect again with a read, to run the checks the cache spared: never while a save
        waits for review or confirmation, which a new item would drop."""
        return self.needs_read and (self.state == "saved" or self.collectable)

    @property
    def retryable(self) -> bool:
        """Resend the unconfirmed save, or review the conflicting values."""
        return self.state in RETRYABLE

    @property
    def saved_record(self) -> SavedFile | None:
        """The catalog record and local snapshot, once the server confirmed the save."""
        if self.state != "saved" or self.result is None or self.hashed is None:
            return None
        return SavedFile(self.path, self.result.file_id, self.hashed)

    @property
    def catalog_file_id(self) -> int | None:
        """The catalog file this is: the saved record, or an exact match found earlier."""
        if self.result is not None:
            return self.result.file_id
        if self.identification is not None and self.identification.exact_match is not None:
            return self.identification.exact_match.id
        return None

    def copy(self) -> CollectedFile:
        """An independent copy for background work; the lists it changes are not shared."""
        return dataclasses.replace(
            self, warnings=list(self.warnings), conflicts=list(self.conflicts)
        )


@dataclass(frozen=True, slots=True)
class Selection:
    """What a selection of files and folders comes to, and what was left out of it."""

    files: list[Path]
    left_out: int = 0  # Files in the folders that are not videos.
    missing: int = 0  # Selected paths that no longer exist.
    # Folders with no video directly inside but with subfolders, when those were not searched,
    # and how many subfolders each has.
    unsearched: list[tuple[Path, int]] = field(default_factory=list[tuple[Path, int]])


def _until[T](cancelled: Callable[[], bool] | None, values: Iterable[T]) -> Iterator[T]:
    """``values``, ending early once ``cancelled`` says so."""
    for value in values:
        if cancelled is not None and cancelled():
            return
        yield value


def _entries_below(folder: Path) -> Iterator[Path]:
    """Everything in ``folder`` and its subfolders, without entering linked folders or folders
    that cannot be listed.

    Unlike the paths of ``Path.rglob``, these know from the listing what they are (``Path.info``),
    so telling files from folders needs no check on disk for each."""
    folders = [folder]
    while folders:
        try:
            entries = folders.pop().iterdir()
        except OSError:
            continue
        for entry in entries:
            yield entry
            if entry.info.is_dir(follow_symlinks=False):
                folders.append(entry)


def select(
    paths: Iterable[Path],
    include_subfolders: bool,
    cancelled: Callable[[], bool] | None = None,
) -> Selection:
    """Explicit files always; folders contribute video files (recursively only if asked), and
    those with one of ``MISNAMED_EXTENSIONS``, so that they are listed with what is wrong.

    This lists folders and checks the selected paths on disk, so the window runs it off the UI
    thread. A file found in a folder is not checked by itself, only a link is: on a network drive
    each check can take a round trip. Once ``cancelled``, it stops with only part of the
    selection."""
    wanted = VIDEO_EXTENSIONS | MISNAMED_EXTENSIONS
    seen: set[Path] = set()
    resolved: dict[Path, Path] = {}  # The folders of the files found, each resolved once.
    out: list[Path] = []
    left_out = missing = 0
    unsearched: list[tuple[Path, int]] = []

    def real_path(found: Path) -> Path:
        """``found.resolve()`` for a file found in a folder."""
        if found.info.is_symlink():
            return found.resolve()
        folder = found.parent
        if folder not in resolved:
            resolved[folder] = folder.resolve()
        return resolved[folder] / found.name

    for path in _until(cancelled, paths):
        candidates: list[Path]
        key_of = Path.resolve
        if path.is_dir():
            key_of = real_path
            walker = _entries_below(path) if include_subfolders else path.iterdir()
            files: list[Path] = []
            subfolders = 0
            for entry in _until(cancelled, walker):
                if entry.info.is_file():
                    files.append(entry)
                elif entry.info.is_dir():
                    subfolders += 1
            candidates = sorted(p for p in files if p.suffix.lower() in wanted)
            left_out += len(files) - len(candidates)
            if not candidates and subfolders and not include_subfolders:
                unsearched.append((path, subfolders))
        elif path.is_file():
            candidates = [path]
        else:
            missing += 1
            continue
        for candidate in _until(cancelled, candidates):
            key = key_of(candidate)
            if key not in seen:
                seen.add(key)
                out.append(candidate)
    return Selection(out, left_out, missing, unsearched)


def misnamed(path: Path) -> bool:
    """Whether the file has an extension it must be renamed from before it is collected."""
    return path.suffix.lower() in MISNAMED_EXTENSIONS


def collect_one(
    client: VidexClient,
    path: Path,
    ffprobe: str | None = None,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    origins: list[CollectionOrigin] | None = None,
    cache: HashCache | None = None,
    verify: bool = False,
) -> CollectedFile:
    """Collect one file; `origins` are user-confirmed origins sent with the save.

    With `cache`, an unchanged file's fingerprint (and inspection) is reused unless `verify`."""
    item = prepare(path, ffprobe, progress, cancelled, cache, verify)
    submit_many(client, [item], origins)
    return item


CANCELLED = "Cancelled before it was saved."  # The file stays queued for the next Collect.


def prepare(
    path: Path,
    ffprobe: str | None = None,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    cache: HashCache | None = None,
    verify: bool = False,
    read_outdated: bool = False,
) -> CollectedFile:
    """The local part of collecting: fingerprint (read, or from `cache`) and inspection.

    `verify` reads the file even if the cache knows it; `read_outdated` reads it only when its
    last read was under an older read version, so the checks that need a read run again.

    A file to read is inspected first: the packet scan needs what the inspection finds, and runs
    while the file is hashed (``_read``).

    A file with one of ``MISNAMED_EXTENSIONS`` is only inspected, to say what to rename it to:
    it fails without being read, remembered or sent, even if the cache knows it.

    `progress` gets (bytes, file size) as the file is read.

    The result is ``ready`` to submit, or already final (failed, or cancelled and queued)."""
    item = CollectedFile(path)
    if misnamed(path) and path.is_file():
        inspected, _ = _inspect(item, ffprobe)
        container = None if inspected is None else inspected.technical.container
        item.warnings.clear()  # Those of a save without metadata; nothing is saved here.
        item.move_to("failed", misnamed_message(path, container))
        return item
    cached = None if cache is None else cache.lookup(path)
    if verify or (read_outdated and cached is not None and not cached.full_read_current):
        spared = None
    else:
        spared = cached  # Stands in for reading the file.
    before: LocalSnapshot | None = None  # A file to read, as it was before its inspection.
    if spared is not None:
        hashed_at_ns = spared.hashed_at_ns
        item.hashed = HashResult(spared.fingerprint, spared.snapshot, spared.zero_blocks)
        item.from_cache = True
    else:
        hashed_at_ns = time.time_ns()
        try:
            before = LocalSnapshot.of(path)
        except OSError as exc:
            return _read_failure(item, HashError(exc.strerror or str(exc)))

    inspected = None if spared is None else spared.inspection
    unreadable: tuple[DetectionInput, ...] = ()
    # Without detections, its checks could not finish then: try them again.
    inspect_now = inspected is None or inspected.detections is None
    if inspect_now:
        inspected, unreadable = _inspect(item, ffprobe)
        item.inspected_again = item.from_cache and inspected is not None

    timeline = None if spared is None else spared.timeline
    if before is not None:
        try:
            hashed, timeline = _read(path, before.size, inspected, ffprobe, progress, cancelled)
            if hashed.snapshot != before:
                raise FileChangedError("the file changed between inspecting and hashing it")
        except HashError as exc:
            return _read_failure(item, exc)
        item.hashed = hashed
        _add_read_warnings(item, hashed, cached, timeline)
    assert item.hashed is not None

    item.inspection = _with_stream_size(UNKNOWN if inspected is None else inspected, timeline)
    item.warnings.extend(item.inspection.warnings)
    # From the name the file has now: an inspection from the cache may predate a rename.
    if mismatch := extension_warning(path, item.inspection.technical.container):
        item.warnings.append(mismatch)
    if not item.hashed.snapshot.matches(path):
        # Never combine a hash and metadata from different versions of the file.
        item.move_to("failed", "The file changed during collection; try again.")
        item.hashed = None
        return item
    learned = spared is None or (inspect_now and inspected is not None)
    if cache is not None and learned:
        entry = CachedFile(
            item.hashed.fingerprint,
            item.hashed.snapshot,
            hashed_at_ns,
            inspected,
            item.hashed.zero_blocks,
            timeline,
            # Only for a file that was not read: a read sets zero blocks, which mark it current.
            None if spared is None else spared.full_read_version,
        )
        _remember(cache, item, entry)
    _add_detections(item, timeline, unreadable)
    return item


def _read(
    path: Path,
    size: int,
    inspected: Inspection | None,
    ffprobe: str | None,
    progress: Callable[[int, int], None] | None,
    cancelled: Callable[[], bool] | None,
) -> tuple[HashResult, Timeline | None]:
    """Read the whole file, of ``size`` bytes: hash it and, when it was ``inspected``, scan its
    packets.

    Both run at the same time, so the disk is read once: whichever is behind finds what the
    other just read still in the system's file cache. One after the other, the second would
    read a file larger than that cache from the disk again. Each reads the whole file itself,
    so how far apart they are changes only the speed. When one fails, the other stops.

    Raises ``HashError`` when the file was not hashed completely (``HashCancelled`` when either
    was cancelled)."""
    if inspected is None:  # Without an inspection there is no container to scan by.
        return hash_file(path, progress, cancelled), None
    stop = threading.Event()

    def stopped() -> bool:
        return stop.is_set() or (cancelled is not None and cancelled())

    def hashing_ended(future: Future[HashResult]) -> None:
        if future.exception() is not None:
            stop.set()

    reading = _ReadProgress(progress, size)
    with ThreadPoolExecutor(1, thread_name_prefix="hash") as pool:
        hashing = pool.submit(hash_file, path, reading.hashing, stopped)
        hashing.add_done_callback(hashing_ended)
        timeline = None
        try:
            timeline = scan_timeline(
                path,
                inspected.technical.container,
                ffprobe,
                reading.scanning,
                stopped,
                inspected.primary_index,
                inspected.technical.duration_us,
            )
            reading.scanning(size)  # Also when it could not finish.
        except ScanCancelled:
            stop.set()
        except BaseException:
            stop.set()
            raise
        hashed = hashing.result()  # Its error says why the scan was stopped, if it was.
    if timeline is None:
        raise HashCancelled("cancelled")
    return hashed, timeline


def _read_failure(item: CollectedFile, error: HashError) -> CollectedFile:
    """``item`` after a read that did not finish: it says only why, as nothing else found about
    the file is kept."""
    item.warnings.clear()
    if isinstance(error, HashCancelled):
        item.message = CANCELLED
    elif isinstance(error, FileChangedError):
        item.move_to("failed", "The file changed while it was read; try again.")
    else:
        item.move_to("failed", f"Could not read the file: {error}")
    return item


def _inspect(
    item: CollectedFile, ffprobe: str | None
) -> tuple[Inspection | None, tuple[DetectionInput, ...]]:
    """The file's inspection, or None with a warning when it failed, and then the issues that
    say why when the file's content is the reason."""
    try:
        return inspect(item.path, ffprobe), ()
    except InspectionError as exc:
        item.warnings.append(f"Inspection failed: {exc}. Saved without technical metadata.")
        return None, exc.detections if isinstance(exc, UnreadableFile) else ()


def _remember(cache: HashCache, item: CollectedFile, entry: CachedFile) -> None:
    """Store ``entry``, or warn: a cache that cannot be written never stops a collection."""
    try:
        cache.store(item.path, entry)
    except CacheError as exc:
        item.warnings.append(f"The local hash cache could not be updated: {exc}")


def _add_read_warnings(
    item: CollectedFile, hashed: HashResult, cached: CachedFile | None, timeline: Timeline | None
) -> None:
    """Warn when the content differs from the ``cached`` one although the file looks unchanged,
    and when the checks for skipped and repeated segments are incomplete."""
    if (
        cached is not None
        and cached.snapshot == hashed.snapshot
        and cached.fingerprint != hashed.fingerprint
    ):
        item.warnings.append(
            "The content differs from when this file was last collected, although its size "
            "and modification time did not change. The new fingerprint is used."
        )
    if timeline is not None and not timeline.complete:
        item.warnings.append(
            "Skipped or repeated download segments could not be checked, so the detected "
            "issues of this file are incomplete."
        )


def _with_stream_size(inspection: Inspection, timeline: Timeline | None) -> Inspection:
    """The inspection with the video stream size the packet scan of a read measured."""
    if timeline is None or timeline.video_bytes is None:
        return inspection
    technical = inspection.technical.model_copy(update={"video_stream_bytes": timeline.video_bytes})
    return dataclasses.replace(inspection, technical=technical)


def _add_detections(
    item: CollectedFile, timeline: Timeline | None, unreadable: tuple[DetectionInput, ...]
) -> None:
    """The set to send, with a warning for each issue found, and one when the cache spared a
    read that checks still needed: they never ran, or did not finish. The timeline of an
    ``unreadable`` file cannot be checked, so it needs no read for that."""
    assert item.hashed is not None and item.inspection is not None
    item.detections = detection_set(
        item.hashed.zero_blocks, item.inspection.detections, timeline, unreadable
    )
    unchecked = not unreadable and (timeline is None or timeline.failed)
    if item.from_cache and (item.hashed.zero_blocks is None or unchecked):
        item.needs_read = True
        item.warnings.append(NEEDS_READ_WARNING)
    if item.detections is not None:
        item.warnings.extend(
            f"Detected: {describe(d.code, dict(d.details))}"
            for d in display_order(item.detections.items)
        )


class _ReadProgress:
    """A file's progress while it is hashed and its packets are scanned at the same time, each
    on its own thread: the average of how far the two are."""

    def __init__(self, report: Callable[[int, int], None] | None, size: int) -> None:
        self._report = report
        self._size = size
        self._hashed = self._scanned = 0
        self._lock = threading.Lock()  # Held while reporting, so progress never goes back.

    def hashing(self, done: int, _size: int) -> None:
        with self._lock:
            self._hashed = done
            self._send()

    def scanning(self, position: int) -> None:
        with self._lock:
            self._scanned = position
            self._send()

    def _send(self) -> None:
        if self._report is not None:
            self._report((self._hashed + self._scanned) // 2, self._size)


NEEDS_READ_WARNING = (
    "The detected-issue checks that need a full read did not run or finish; choose Read again "
    "from the file's menu to run them."
)


def needs_read_note(count: int) -> str:
    """The end-of-collection note for files sent with incomplete detected issues because the
    cache spared reading them; empty when there are none."""
    if not count:
        return ""
    files, whose, them = f"{count} files were", "their", "them"
    if count == 1:
        files, whose, them = "1 file was", "its", "it"
    return (
        f"{files} not read again, so {whose} detected issues are incomplete; right-click {them} "
        "and choose Read again to complete them."
    )


def ready(item: CollectedFile) -> bool:
    """Prepared and not yet sent: fingerprinted, inspected, and never submitted."""
    return (
        item.state == "queued"
        and item.hashed is not None
        and item.inspection is not None
        and item.command is None
    )


def submit_many(
    client: VidexClient, items: list[CollectedFile], origins: list[CollectionOrigin] | None = None
) -> None:
    """Identify and save each ``ready`` item, in batches of at most ``client.batch_limit``.

    Every item gets its own command and operation ID, so a later retry resends just that one."""
    pending = [i for i in items if ready(i)]
    size = client.batch_limit
    for start in range(0, len(pending), size):
        chunk = pending[start : start + size]
        failure = _identify(client, chunk)
        for item in chunk:
            assert item.hashed is not None and item.inspection is not None
            item.command = CollectionSave(
                operation_id=new_operation_id(),
                fingerprint=item.hashed.fingerprint,
                filename=item.path.name,
                technical=item.inspection.technical,
                origins=origins or [],
                detections=item.detections,
            )
        _save_many(client, chunk)
        for item in chunk:
            # Unless the save failed for the same reason, which its message then says.
            if failure is not None and failure not in item.message:
                item.warnings.append(f"Identification unavailable: {failure}")
            if item.from_cache and item.state == "saved":
                item.message += (
                    " (unchanged; inspected again, not read in full)"
                    if item.inspected_again
                    else " (unchanged; not read again)"
                )


def _identify(client: VidexClient, items: list[CollectedFile]) -> str | None:
    """Fill in each item's identification; returns why it failed, or None."""
    requests: list[IdentificationRequest] = []
    for item in items:
        assert item.hashed is not None
        requests.append(
            IdentificationRequest(fingerprint=item.hashed.fingerprint, filename=item.path.name)
        )
    try:
        results = client.identify_many(requests)
    except (ApiError, UncertainOutcome) as exc:
        return str(exc)
    for item, result in zip(items, results, strict=True):
        item.identification = result
    return None


def _save_many(client: VidexClient, items: list[CollectedFile]) -> None:
    commands = [i.command for i in items if i.command is not None]
    assert len(commands) == len(items)
    outcomes: list[SaveOutcome]
    try:
        outcomes = client.save_collections(commands)
    except (ApiError, UncertainOutcome) as exc:
        outcomes = [exc] * len(items)
    for item, outcome in zip(items, outcomes, strict=True):
        _apply_save(item, outcome)


def save(client: VidexClient, item: CollectedFile) -> None:
    """Send (or resend, unchanged) the item's collection command."""
    if item.command is None:
        return
    outcome: SaveOutcome
    try:
        outcome = client.save_collection(item.command)
    except (ApiError, UncertainOutcome) as exc:
        outcome = exc
    _apply_save(item, outcome)


def _apply_save(item: CollectedFile, outcome: SaveOutcome) -> None:
    if isinstance(outcome, UncertainOutcome):
        msg = f"The save is not confirmed; retry it. ({outcome})"
        item.move_to("uncertain", msg)
        return
    if isinstance(outcome, ApiError):
        if outcome.code == "collection_review_required":
            item.conflicts = _CONFLICTS.validate_python(outcome.details.get("conflicts", []))
            item.move_to("review", "Collected values differ from the catalog; review them.")
        elif outcome.code == "merge_required":
            item.move_to("merge_required", _merge_message(outcome.details))
        else:
            item.move_to("failed", outcome.message)
        return
    result, _ = outcome
    item.result = result
    # The Catalog column shows the file number.
    item.move_to("saved", "Added to the catalog" if result.created else "Already in the catalog")


def _merge_message(details: dict[str, JsonValue]) -> str:
    survivor, provisional = details.get("file_id"), details.get("provisional_file_id")
    records = (
        f"file #{survivor} and provisional record #{provisional}"
        if isinstance(survivor, int) and isinstance(provisional, int)
        else "two records"
    )
    return f"The catalog must merge {records} first; after merging them, Collect again."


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
        item.move_to("review", "The catalog changed meanwhile; review the values again.")
        return
    item.command = CollectionSave(
        operation_id=new_operation_id(),
        fingerprint=collection.fingerprint,
        filename=collection.filename,
        technical=collection.technical,
        origins=collection.origins,
        detections=collection.detections,
        preview_token=preview.preview_token,
    )
    save(client, item)
