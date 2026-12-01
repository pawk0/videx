"""A local cache of fingerprints and inspection results, so unchanged files are not read again.

Entries are keyed by filesystem identity (device and file ID), so a file renamed or moved on the
same volume still matches. Filesystems that report no file ID fall back to the resolved path.
An entry is used only when the file's size and modification time are unchanged, and only when
the file was last modified well before hashing began: otherwise a write in the same timestamp
tick (2 s on FAT/exFAT) could change the content without changing the snapshot.

The cache never stops a collection: an unreadable or broken database is treated as empty, and
a failed write is reported to the caller as ``CacheError``. It lives on this computer only and
is never sent to the server.
"""

import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from videx_collector.hashing import LocalSnapshot
from videx_collector.inspection import INSPECTION_VERSION, Inspection
from videx_contracts.common import Fingerprint, TechnicalMetadata

# A file modified less than this long before hashing began is hashed again next time.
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


class CacheError(Exception):
    """The cache could not be written; collection continues without it."""


@dataclass(frozen=True, slots=True)
class CachedFile:
    """A fingerprint known for one version of a file, with its inspection if one succeeded.

    ``hashed_at_ns`` is the wall-clock time at which hashing began."""

    fingerprint: Fingerprint
    snapshot: LocalSnapshot
    hashed_at_ns: int
    inspection: Inspection | None = None


def cache_key(path: Path, snapshot: LocalSnapshot) -> str:
    if snapshot.inode:
        return f"id:{snapshot.device}:{snapshot.inode}"
    return f"path:{path.resolve()}"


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
                        _ = conn.execute(_SCHEMA)
                except BaseException:
                    conn.close()
                    raise
                self._ready = True
            return conn

    def lookup(self, path: Path) -> CachedFile | None:
        """The trusted entry for the file as it is now, or None (also when anything fails)."""
        try:
            snapshot = LocalSnapshot.of(path)
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT size, mtime_ns, hash_algorithm, full_hash, hashed_at_ns,"
                    " inspection_version, technical, warnings FROM files WHERE key = ?",
                    (cache_key(path, snapshot),),
                ).fetchone()
        except OSError, sqlite3.Error:
            return None
        if row is None:
            return None
        size, mtime_ns, algorithm, full_hash, hashed_at_ns, version, technical, warnings = row
        if (size, mtime_ns) != (snapshot.size, snapshot.mtime_ns):
            return None
        if hashed_at_ns - mtime_ns < RACY_WINDOW_NS:
            return None
        try:
            fingerprint = Fingerprint(hash_algorithm=algorithm, full_hash=full_hash, byte_size=size)
            inspection = None
            if version == INSPECTION_VERSION and technical is not None:
                inspection = Inspection(
                    TechnicalMetadata.model_validate_json(technical),
                    [str(w) for w in json.loads(warnings or "[]")],
                )
        except ValueError:
            return None  # A damaged row is a miss; the next store replaces it.
        return CachedFile(fingerprint, snapshot, hashed_at_ns, inspection)

    def store(self, path: Path, entry: CachedFile) -> None:
        """Remember ``entry`` for the file at ``path``, replacing any earlier one."""
        inspection = entry.inspection
        fp = entry.fingerprint
        try:
            with closing(self._connect()) as conn, conn:
                _ = conn.execute(
                    "INSERT OR REPLACE INTO files (key, size, mtime_ns, hash_algorithm,"
                    " full_hash, hashed_at_ns, inspection_version, technical, warnings)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                    ),
                )
        except (OSError, sqlite3.Error) as exc:
            raise CacheError(str(exc)) from exc
