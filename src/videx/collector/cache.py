"""Fingerprints and inspections of files on this computer, so unchanged files are not read again.

An entry is keyed by device and file ID, so a file renamed or moved on the same volume still
matches; filesystems without file IDs fall back to the path. It is used only while the file's
size and modification time are unchanged, and only if the file was last modified well before
it was hashed: a write within the same timestamp tick (2 s on FAT) could otherwise go unseen.
Any failure reads as a miss and never stops a collection. Nothing here is sent to the server.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from videx.collector.media import INSPECTION_VERSION, Snapshot
from videx.wire import Fingerprint, Technical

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


@dataclass(frozen=True, slots=True)
class Known:
    """What was read from one version of a file; ``hashed_at_ns`` is when reading began."""

    fingerprint: Fingerprint
    hashed_at_ns: int
    inspection: tuple[Technical, list[str]] | None


def _key(path: Path, snapshot: Snapshot) -> str:
    return f"id:{snapshot.device}:{snapshot.inode}" if snapshot.inode else f"path:{path.resolve()}"


class HashCache:
    """Safe from any thread: each call opens its own short connection."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute(_SCHEMA)
        return conn

    def lookup(self, path: Path, snapshot: Snapshot) -> Known | None:
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT size, mtime_ns, full_hash, hashed_at_ns, inspection_version,"
                    " technical, warnings FROM files WHERE key = ? AND hash_algorithm = 'blake3'",
                    (_key(path, snapshot),),
                ).fetchone()
        except OSError, sqlite3.Error:
            return None
        if row is None or (row[0], row[1]) != (snapshot.size, snapshot.mtime_ns):
            return None
        size, mtime_ns, full_hash, hashed_at_ns, version, technical, warnings = row
        if hashed_at_ns - mtime_ns < RACY_WINDOW_NS:
            return None
        try:
            fingerprint = Fingerprint(full_hash=full_hash, byte_size=size)
            inspection = None
            if version == INSPECTION_VERSION and technical:
                found = Technical.model_validate_json(technical)
                inspection = (found, [str(w) for w in json.loads(warnings or "[]")])
        except ValidationError, ValueError:
            return None  # A damaged row is a miss; the next store replaces it.
        return Known(fingerprint, hashed_at_ns, inspection)

    def store(self, path: Path, snapshot: Snapshot, known: Known) -> None:
        technical, warnings = known.inspection or (None, [])
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    "INSERT OR REPLACE INTO files VALUES (?, ?, ?, 'blake3', ?, ?, ?, ?, ?)",
                    (
                        _key(path, snapshot),
                        snapshot.size,
                        snapshot.mtime_ns,
                        known.fingerprint.full_hash,
                        known.hashed_at_ns,
                        INSPECTION_VERSION if technical else None,
                        technical.model_dump_json() if technical else None,
                        json.dumps(warnings) if technical else None,
                    ),
                )
        except OSError, sqlite3.Error:
            return  # The next collection reads the file again; nothing else is lost.
