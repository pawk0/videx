"""The local disk: which files a selection means, renaming safely, and finding catalog files.

Finding a catalog file looks first at files already in the collector's list, then lists the
library folders: a candidate has the file's exact size and either its identity tag or one of
its known names. The hash cache can confirm or exclude a candidate; nothing is hashed here.
"""

import errno
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from videx.collector.cache import HashCache
from videx.collector.media import VIDEO_EXTENSIONS, Snapshot
from videx.tags import IdentityTag, parse_tag
from videx.wire import FileInfo, check_basename

_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10))}
)


def videos_in(paths: Iterable[Path], *, subfolders: bool) -> list[Path]:
    """Files given directly, and the video files in folders given, once each, in order."""
    found: dict[Path, Path] = {}
    for path in paths:
        inside = (path.rglob("*") if subfolders else path.iterdir()) if path.is_dir() else [path]
        for file in sorted(inside):
            if file.is_file() and (file == path or file.suffix.lower() in VIDEO_EXTENSIONS):
                found.setdefault(file.resolve(), file)
    return list(found.values())


def destination_problem(source: Path, name: str, platform: str = sys.platform) -> str | None:
    """Why ``name`` cannot be the new name of ``source``, or None."""
    try:
        check_basename(name)
    except ValueError as error:
        return str(error)
    windows = platform.startswith("win")
    problems = {
        "it has characters Windows does not allow": windows
        and any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name),
        "it ends with a dot or space, which Windows does not allow": windows
        and name.endswith((".", " ")),
        "it is a reserved device name on Windows": windows
        and name.split(".", maxsplit=1)[0].rstrip(" ").upper() in _RESERVED,
        "it is longer than 255 characters": len(name.encode("utf-16-le" if windows else "utf-8"))
        > (510 if windows else 255),
        "a file with that name already exists": occupied(source, source.with_name(name)),
    }
    return next((problem for problem, applies in problems.items() if applies), None)


def occupied(source: Path, destination: Path) -> bool:
    if not os.path.lexists(destination):
        return False
    try:
        return not source.samefile(destination)  # A case-only rename names the same file.
    except OSError:
        return True


def rename_no_replace(source: Path, destination: Path) -> None:
    """Rename, never overwriting a file that appears at the destination meanwhile."""
    if occupied(source, destination):
        raise FileExistsError(errno.EEXIST, "a file with that name already exists")
    if os.name == "nt" or os.path.lexists(destination):
        # Windows never replaces a file on rename; an existing name here is this very file,
        # differing only in case.
        source.rename(destination)
        return
    try:
        os.link(source, destination)  # Fails, atomically, when the destination exists.
    except FileExistsError:
        raise
    except OSError:
        source.rename(destination)  # No hard links here: the check above leaves a small race.
        return
    source.unlink()


# ---------------------------------------------------------------- finding catalog files


@dataclass(frozen=True, slots=True)
class Copy:
    path: Path
    confirmed: bool  # The hash cache knows its bytes are the catalog file's.


def _named(info: FileInfo, name: str) -> bool:
    tag = parse_tag(name)
    tagged = isinstance(tag, IdentityTag) and (info.full_hash or "").startswith(tag.hash_prefix)
    return tagged or name.casefold() in {n.casefold() for n in info.filenames}


def _verdict(cache: HashCache | None, path: Path, info: FileInfo) -> bool | None:
    """Whether the cache knows the file at ``path`` to be ``info``'s bytes; None if unknown."""
    try:
        known = cache.lookup(path, Snapshot.of(path)) if cache else None
    except OSError:
        return False
    return None if known is None else known.fingerprint.full_hash == info.full_hash


def search(
    infos: list[FileInfo],
    folders: list[Path],
    cache: HashCache | None,
    cancelled: Callable[[], bool],
) -> tuple[dict[int, list[Copy]], list[str]]:
    """Copies of each file in ``folders``, best first, and the folders that could not be read."""
    found: dict[int, list[Copy]] = {i.id: [] for i in infos}
    problems: list[str] = []
    for folder in folders:
        walk = folder.walk(on_error=lambda e: problems.append(f"{e.filename}: {e.strerror}"))
        for directory, _, names in walk:
            if cancelled():
                return found, problems
            for name in (n for n in names if Path(n).suffix.lower() in VIDEO_EXTENSIONS):
                _consider(directory / name, infos, cache, found)
    for copies in found.values():
        copies.sort(key=lambda c: not c.confirmed)
    return found, problems


def _consider(
    path: Path, infos: list[FileInfo], cache: HashCache | None, found: dict[int, list[Copy]]
) -> None:
    for info in (i for i in infos if _named(i, path.name)):
        try:
            same_size = path.stat().st_size == info.byte_size
        except OSError:
            continue
        verdict = _verdict(cache, path, info) if same_size else False
        if verdict is not False and path not in {c.path for c in found[info.id]}:
            found[info.id].append(Copy(path, bool(verdict)))
