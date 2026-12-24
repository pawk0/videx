"""BLAKE3 hashing and local file snapshots (docs/DESIGN.md "Renaming", "Identification").

A snapshot records filesystem identity, size, and modification time. It stays in collector
memory only and is compared before each local rename instead of re-hashing.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import blake3

from videx_collector.detection.read import ZERO_BLOCK, ZeroBlocks, ZeroScan
from videx_collector.detection.structure import padding
from videx_contracts.common import Fingerprint

CHUNK_SIZE = 16 * 1024 * 1024
assert CHUNK_SIZE % ZERO_BLOCK == 0  # Chunks hold whole blocks for the zero-block check.


class HashError(Exception):
    """The file could not be read completely."""


class FileChangedError(HashError):
    """The file changed while it was being read; the result is discarded."""


class HashCancelled(HashError):
    """The caller cancelled hashing before the file was read completely."""


@dataclass(frozen=True, slots=True)
class LocalSnapshot:
    device: int
    inode: int
    size: int
    mtime_ns: int

    @classmethod
    def of(cls, path: Path) -> LocalSnapshot:
        st = path.stat()
        return cls(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    def matches(self, path: Path) -> bool:
        """True when the file still has the same identity, size, and modification time."""
        try:
            return LocalSnapshot.of(path) == self
        except OSError:
            return False


@dataclass(frozen=True, slots=True)
class HashResult:
    fingerprint: Fingerprint
    snapshot: LocalSnapshot
    # The zero-block check made while reading; None when the file was not read (cached).
    zero_blocks: ZeroBlocks | None = None


def hash_file(
    path: Path,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> HashResult:
    """Hash the whole file, verifying it did not change while being read, and check it for
    zero-filled blocks on the way (videx_collector.detection.read)."""
    try:
        before = LocalSnapshot.of(path)
        hasher = blake3.blake3(max_threads=blake3.blake3.AUTO)
        zeros = ZeroScan()
        done = 0
        with path.open("rb") as handle:
            while chunk := handle.read(CHUNK_SIZE):
                hasher.update(chunk)
                zeros.feed(done, chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, before.size)
                if cancelled is not None and cancelled():
                    raise HashCancelled("cancelled")
        areas = padding(path, zeros.end) if zeros.end else []
        after = LocalSnapshot.of(path)
    except OSError as exc:
        raise HashError(exc.strerror or str(exc)) from exc
    if before != after or done != after.size:
        raise FileChangedError("the file changed while it was being hashed")
    return HashResult(
        Fingerprint(hash_algorithm="blake3", full_hash=hasher.hexdigest(), byte_size=done),
        after,
        zeros.result(areas),
    )
