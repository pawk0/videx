"""Find local copies of catalog files for a comparison (docs/DESIGN.md "Comparing local copies").

Paths are not stored, so every request looks again: first among files in the collector's current
list, then in the configured library folders. Folders are listed, never read; the hash cache can
confirm or exclude a candidate, but nothing is hashed. Nothing found here is remembered.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from videx_collector.cache import HashCache
from videx_collector.client import ApiError, UncertainOutcome
from videx_collector.collecting import VIDEO_EXTENSIONS
from videx_contracts.api.resources import File
from videx_contracts.tags import parse_identity_tag

# How a candidate was found, best first: already in the collector's list (hashed this session),
# carrying the file's identity tag, or bearing one of its encountered filenames.
type MatchKind = Literal["listed", "tag", "filename"]
KIND_ORDER: dict[MatchKind, int] = {"listed": 0, "tag": 1, "filename": 2}


class FileSource(Protocol):
    def file(self, file_id: int) -> File: ...


@dataclass(frozen=True, slots=True)
class Candidate:
    path: Path
    kind: MatchKind
    confirmed: bool  # Its bytes are known to be the catalog file's, not only its name and size.

    @property
    def rank(self) -> tuple[int, int]:
        return (0 if self.confirmed else 1, KIND_ORDER[self.kind])


@dataclass(frozen=True, slots=True)
class Target:
    """What identifies one catalog file's local copies by name and size."""

    file_id: int
    hash_algorithm: str | None
    full_hash: str | None
    byte_size: int | None
    filenames: frozenset[str]  # Case-folded.

    @classmethod
    def of(cls, record: File) -> Target:
        fp = record.fingerprint
        return cls(
            record.id,
            fp.hash_algorithm,
            fp.full_hash,
            fp.byte_size,
            frozenset(name.casefold() for name in record.filenames),
        )

    def name_match(self, name: str) -> MatchKind | None:
        """How ``name`` points at this file, ignoring its size; None when it does not."""
        if self.full_hash is not None:
            tag = parse_identity_tag(name).tag
            # The video number is ignored: a video merge can leave it stale.
            if tag is not None and self.full_hash.startswith(tag.hash_prefix):
                return "tag"
        if name.casefold() in self.filenames:
            return "filename"
        return None


@dataclass(slots=True)
class Search:
    found: dict[int, list[Candidate]]
    problems: list[str] = field(default_factory=list[str])


def search(
    targets: Sequence[Target],
    folders: Iterable[Path],
    cache: HashCache | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Search:
    """List ``folders`` and their subfolders once, collecting candidates for every target.

    A candidate has exactly the target's byte size, so a record without a known size has none.
    When the hash cache knows a candidate as it is now, its hash confirms or excludes it."""
    result = Search({t.file_id: [] for t in targets})
    sized = [t for t in targets if t.byte_size is not None]
    if not sized:
        return result
    seen: set[Path] = set()

    def unreadable(error: OSError) -> None:
        result.problems.append(f"{error.filename}: {error.strerror or error}")

    for folder in folders:
        if not folder.is_dir():
            result.problems.append(f"{folder}: not a folder")
            continue
        for directory, _dirs, names in folder.walk(on_error=unreadable):
            if cancelled is not None and cancelled():
                return result
            for name in names:
                if Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                matches = [(t, kind) for t in sized if (kind := t.name_match(name)) is not None]
                if not matches:
                    continue
                path = directory / name
                key = path.absolute()
                if key in seen:  # Folders that overlap list some files twice.
                    continue
                seen.add(key)
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                for target, kind in matches:
                    if size != target.byte_size:
                        continue
                    confirmed = _cache_verdict(cache, path, target)
                    if confirmed is not False:
                        result.found[target.file_id].append(Candidate(path, kind, bool(confirmed)))
    return result


def _cache_verdict(cache: HashCache | None, path: Path, target: Target) -> bool | None:
    """True or False when the hash cache knows this file's bytes; None when it cannot tell."""
    if cache is None or target.full_hash is None:
        return None
    entry = cache.lookup(path)
    if entry is None:
        return None
    fp = entry.fingerprint
    return fp.hash_algorithm == target.hash_algorithm and fp.full_hash == target.full_hash


def best(candidates: Sequence[Candidate]) -> list[Candidate]:
    """The equally best candidates. Confirmed ones share their bytes, so one is enough."""
    if not candidates:
        return []
    top = min(c.rank for c in candidates)
    chosen = [c for c in candidates if c.rank == top]
    return chosen[:1] if chosen[0].confirmed else chosen


@dataclass(slots=True)
class Located:
    file_id: int
    record: File | None  # None when the file was in the list or its record could not be read.
    candidates: list[Candidate]  # The equally best ones; empty when nothing was found.
    error: str | None = None


def locate(
    source: FileSource,
    file_ids: Sequence[int],
    listed: Mapping[int, Path],
    folders: Sequence[Path],
    cache: HashCache | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[list[Located], list[str]]:
    """Find each catalog file: in ``listed`` (verified files of the current list), otherwise
    in ``folders``. Returns one result per file in order, and folder problems met on the way."""
    results: dict[int, Located] = {}
    targets: list[Target] = []
    for file_id in file_ids:
        if file_id in results:
            continue
        if (path := listed.get(file_id)) is not None:
            results[file_id] = Located(file_id, None, [Candidate(path, "listed", True)])
            continue
        try:
            record = source.file(file_id)
        except (ApiError, UncertainOutcome) as exc:
            results[file_id] = Located(file_id, None, [], f"#{file_id}: {exc}")
            continue
        results[file_id] = Located(file_id, record, [])
        targets.append(Target.of(record))
    problems: list[str] = []
    if targets and folders:
        found = search(targets, folders, cache, cancelled)
        problems = found.problems
        for target in targets:
            results[target.file_id].candidates = best(found.found[target.file_id])
    return [results[file_id] for file_id in file_ids], problems
