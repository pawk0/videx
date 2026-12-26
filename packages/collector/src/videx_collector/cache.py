"""A local cache of fingerprints and inspection results, so unchanged files are not read again.

Entries are keyed by filesystem identity (device and file ID), so a file renamed or moved on the
same volume still matches. Filesystems that report no file ID fall back to the resolved path.
A network share, a removable disk or a Btrfs or ZFS volume can get another device number each
time it is mounted, and some shares renumber their files too. So a file without an entry of its
own also matches one made under another device number, by the file ID or by the path it was last
seen at (``_choose``), and the entry then moves to the file's present identity.
An entry is used only when the file's size and modification time are unchanged, and only when
the file was last modified well before collecting it began: otherwise a write in the same timestamp
tick (2 s on FAT/exFAT) could change the content without changing the snapshot.

Entries also remember the detected issues found then (``videx_collector.detection``): the read
checks' findings, which are the zero-block result of the read and the timeline checked with it
(timestamp gaps, fragment numbers, MPEG-TS continuity and video stored twice, with the video
stream size measured from the same packets), and the probe checks' findings with the
inspection. Each group carries the version it was found under and is reused only under the
current one: ``probe_checks_version`` (``PROBE_CHECKS_VERSION``) for the probe checks, which
run again with the inspection, and ``read_checks_version`` (``READ_CHECKS_VERSION``) for the
read checks, which need a full read. A collection that reuses the fingerprint without reading
the file updates the first but not the second, so the cache tells which files were last read
under an older read version.

The cache never stops a collection: an unreadable or broken database is treated as empty, and
a failed write is reported to the caller as ``CacheError``. It lives on this computer only and
is never sent to the server.
"""

import json
import sqlite3
import threading
from contextlib import closing, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from videx_collector.detection.read import Continuity, Fragments, Gaps, Timeline, ZeroBlocks
from videx_collector.detection.repeats import Repeats
from videx_collector.hashing import LocalSnapshot
from videx_collector.inspection import INSPECTION_VERSION, Inspection
from videx_contracts.common import Fingerprint, TechnicalMetadata
from videx_contracts.detections import PROBE_CHECKS_VERSION, READ_CHECKS_VERSION, DetectionInput

# A file modified less than this long before it was collected is hashed again next time.
RACY_WINDOW_NS = 3_000_000_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    key TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    hash_algorithm TEXT NOT NULL,
    full_hash TEXT NOT NULL,
    hashed_at_ns INTEGER NOT NULL,
    inspection_version INTEGER,
    technical TEXT,
    warnings TEXT
)
"""
# Columns added after the first release, so caches made before them are upgraded in place.
_ADDED_COLUMNS = {
    "probe_checks_version": "INTEGER",
    "zero_blocks": "INTEGER",
    "zero_first_offset": "INTEGER",
    "detections": "TEXT",
    "gaps": "TEXT",
    "fragments": "TEXT",
    "continuity": "TEXT",
    "read_checks_version": "INTEGER",
    "video_stream_bytes": "INTEGER",
    "repeats": "TEXT",
    "path": "TEXT",
}
# Finds the entries that may be a file's under another identity (``_choose``).
_INDEX = "CREATE INDEX IF NOT EXISTS files_by_state ON files (size, mtime_ns)"

# The versions' names up to 0.19.0, from when one version covered every check; their values
# continue as the groups' versions.
_RENAMED_COLUMNS = {
    "detector_version": "probe_checks_version",
    "full_read_detector_version": "read_checks_version",
}

# Before the version of the last full read had a column (0.19.0), one version covered every
# check, and a zero-block result was stored only from a read under it (or from the cache while
# still current): carry that over, so an upgraded cache reads no file again.
_FILL_READ_VERSION = (
    "UPDATE files SET read_checks_version = probe_checks_version WHERE zero_blocks IS NOT NULL"
)

_COLUMNS = (
    "size, mtime_ns, hash_algorithm, full_hash, hashed_at_ns, inspection_version, technical,"
    " warnings, probe_checks_version, zero_blocks, zero_first_offset, detections, gaps,"
    " fragments, continuity, read_checks_version, video_stream_bytes, repeats, key, path"
)


class CacheError(Exception):
    """The cache could not be written; collection continues without it."""


@dataclass(frozen=True, slots=True)
class CachedFile:
    """A fingerprint known for one version of a file, with its inspection if one succeeded.

    ``hashed_at_ns`` is the wall-clock time at which collecting began, before the
    inspection and hashing."""

    fingerprint: Fingerprint
    snapshot: LocalSnapshot
    hashed_at_ns: int
    inspection: Inspection | None = None
    # The read checks: None unless the file was last read under the current read version. The
    # timeline is also None when its checks gave nothing; the zero-block check always gives a
    # result, so one here means a read under the current version.
    zero_blocks: ZeroBlocks | None = None
    timeline: Timeline | None = None
    # The read version of the last full read (``read_checks_version``); None when
    # unknown. Stored as the current version whenever ``zero_blocks`` is set.
    full_read_version: int | None = None

    @property
    def full_read_current(self) -> bool:
        """Whether the file was last read under the current read version."""
        return self.full_read_version == READ_CHECKS_VERSION


def _upgrade(conn: sqlite3.Connection) -> None:
    """Create the table, or bring one made by an older collector up to date in place."""
    _ = conn.execute(_SCHEMA)
    present = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    for old, new in _RENAMED_COLUMNS.items():
        # Both are there only when an older collector used the cache after a newer one, and
        # added its own columns again: those are left as they are.
        if old in present and new not in present:
            _ = conn.execute(f"ALTER TABLE files RENAME COLUMN {old} TO {new}")
            present = (present - {old}) | {new}
    had_read_version = "read_checks_version" in present
    for name, kind in _ADDED_COLUMNS.items():
        if name not in present:
            _ = conn.execute(f"ALTER TABLE files ADD COLUMN {name} {kind}")
    if not had_read_version:
        _ = conn.execute(_FILL_READ_VERSION)
    _ = conn.execute(_INDEX)


def cache_key(path: Path, snapshot: LocalSnapshot) -> str:
    if snapshot.inode:
        return f"id:{snapshot.device}:{snapshot.inode}"
    return f"path:{path.resolve()}"


def _path_text(path: Path) -> str:
    """The ``path`` column: made without reading the disk, and with what SQLite cannot store (a
    name that is not valid Unicode) escaped."""
    return str(path.absolute()).encode("utf-8", "backslashreplace").decode("utf-8")


def _choose(
    rows: list[tuple[Any, ...]], key: str, path: str, snapshot: LocalSnapshot
) -> tuple[Any, ...] | None:
    """The entry for the file among ``rows`` (in ``_COLUMNS`` order), or None.

    That is the one under its own ``key`` when its size and modification time match. Otherwise
    it is one with that size and time from another device number, with the same file ID or the
    same path. An entry for the same path but another file ID on the same device is of a file
    since replaced. Entries whose fingerprints differ cannot tell which the file is: none is used.
    """
    state = (snapshot.size, snapshot.mtime_ns)
    same_state = [row for row in rows if row[:2] == state]
    others: list[tuple[Any, ...]] = []
    for row in same_state:
        row_key, row_path = row[18:20]
        if row_key == key:
            return row
        kind, _, identity = row_key.partition(":")
        if kind != "id":
            continue
        device, _, inode = identity.partition(":")
        if device != str(snapshot.device) and (
            (snapshot.inode and inode == str(snapshot.inode)) or row_path == path
        ):
            others.append(row)
    if len({row[2:4] for row in others}) != 1:
        return None
    return max(others, key=lambda row: row[4])  # The last one collected.


class HashCache:
    """Safe to use from any thread: each call opens its own short-lived connection."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._ready = False
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if not self._ready:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=10)
            if not self._ready:
                try:
                    with conn:
                        _upgrade(conn)
                except BaseException:
                    conn.close()
                    raise
                self._ready = True
            return conn

    def lookup(self, path: Path) -> CachedFile | None:
        """The trusted entry for the file as it is now, or None (also when anything fails)."""
        try:
            snapshot = LocalSnapshot.of(path)
            key, path_text = cache_key(path, snapshot), _path_text(path)
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    f"SELECT {_COLUMNS} FROM files WHERE key = ? OR (size = ? AND mtime_ns = ?)",  # noqa: S608 - fixed column names
                    (key, snapshot.size, snapshot.mtime_ns),
                ).fetchall()
        except OSError, sqlite3.Error:
            return None
        row = _choose(rows, key, path_text, snapshot)
        if row is None:
            return None
        (size, mtime_ns, algorithm, full_hash, hashed_at_ns, version, technical, warnings) = row[:8]
        (
            probe_version,
            zero_blocks,
            zero_first_offset,
            detections,
            gap_scan,
            fragment_walk,
            counters,
        ) = row[8:15]
        current = probe_version == PROBE_CHECKS_VERSION  # The probe checks with the inspection.
        full_read_version, video_bytes, repeats = row[15:18]
        read = full_read_version == READ_CHECKS_VERSION  # The read checks of the last full read.
        if hashed_at_ns - mtime_ns < RACY_WINDOW_NS:
            return None
        try:
            fingerprint = Fingerprint(hash_algorithm=algorithm, full_hash=full_hash, byte_size=size)
            inspection = None
            if version == INSPECTION_VERSION and current and technical is not None:
                inspection = Inspection(
                    TechnicalMetadata.model_validate_json(technical),
                    [str(w) for w in json.loads(warnings or "[]")],
                    None
                    if detections is None
                    else tuple(DetectionInput.model_validate(d) for d in json.loads(detections)),
                )
            zeros = None
            if read and zero_blocks is not None:
                zeros = ZeroBlocks(int(zero_blocks), zero_first_offset)
            timeline = None
            if read and (gap_scan is not None or fragment_walk is not None):
                timeline = Timeline(
                    None if gap_scan is None else Gaps(**json.loads(gap_scan)),
                    None if fragment_walk is None else Fragments(**json.loads(fragment_walk)),
                    Continuity() if counters is None else Continuity(**json.loads(counters)),
                    video_bytes,
                    None if repeats is None else Repeats(**json.loads(repeats)),
                )
        except ValueError, TypeError:
            return None  # A damaged row is a miss; the next store replaces it.
        if row[18:20] != (key, path_text):
            self._move(row[18], key, path_text)
        return CachedFile(
            fingerprint, snapshot, hashed_at_ns, inspection, zeros, timeline, full_read_version
        )

    def _move(self, old_key: str, key: str, path: str) -> None:
        """Record an entry's present key and path, best effort: the lookup has succeeded anyway.

        A ``key`` another entry holds is left alone. That entry may be of a file on another
        volume, when two swapped their device numbers, and this one is still found as it is."""
        with suppress(sqlite3.Error), closing(self._connect()) as conn, conn:
            _ = conn.execute(
                "UPDATE OR IGNORE files SET key = ?, path = ? WHERE key = ?", (key, path, old_key)
            )

    def store(self, path: Path, entry: CachedFile) -> None:
        """Remember ``entry`` for the file at ``path``, replacing any earlier one."""
        inspection = entry.inspection
        zeros = entry.zero_blocks
        found = None if inspection is None else inspection.detections
        fp = entry.fingerprint
        try:
            with closing(self._connect()) as conn, conn:
                _ = conn.execute(
                    "INSERT OR REPLACE INTO files (key, size, mtime_ns, hash_algorithm,"
                    " full_hash, hashed_at_ns, inspection_version, technical, warnings,"
                    " probe_checks_version, zero_blocks, zero_first_offset, detections, gaps,"
                    " fragments, continuity, repeats, read_checks_version, video_stream_bytes,"
                    " path)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        cache_key(path, entry.snapshot),
                        entry.snapshot.size,
                        entry.snapshot.mtime_ns,
                        fp.hash_algorithm,
                        fp.full_hash,
                        entry.hashed_at_ns,
                        None if inspection is None else INSPECTION_VERSION,
                        None if inspection is None else inspection.technical.model_dump_json(),
                        None if inspection is None else json.dumps(inspection.warnings),
                        None if inspection is None else PROBE_CHECKS_VERSION,
                        None if zeros is None else zeros.blocks,
                        None if zeros is None else zeros.first_offset,
                        None
                        if found is None
                        else json.dumps([d.model_dump(mode="json") for d in found]),
                        *_timeline_columns(entry.timeline),
                        READ_CHECKS_VERSION if zeros is not None else entry.full_read_version,
                        None if entry.timeline is None else entry.timeline.video_bytes,
                        _path_text(path),
                    ),
                )
        except (OSError, sqlite3.Error) as exc:
            raise CacheError(str(exc)) from exc


def _timeline_columns(timeline: Timeline | None) -> tuple[str | None, ...]:
    """The ``gaps``, ``fragments``, ``continuity`` and ``repeats`` columns; a timeline with
    neither gaps nor fragments reads back as None."""
    if timeline is None:
        return None, None, None, None
    gaps, fragments, repeats = timeline.gaps, timeline.fragments, timeline.repeats
    return (
        None if gaps is None else json.dumps(asdict(gaps)),
        None if fragments is None else json.dumps(asdict(fragments)),
        json.dumps(asdict(timeline.continuity)),
        None if repeats is None else json.dumps(asdict(repeats)),
    )
