import os
from pathlib import Path

import blake3
import pytest
from keyring.backend import KeyringBackend
from keyring.backends.fail import Keyring as FailKeyring

from videx_collector.client import normalize_base_url
from videx_collector.collecting import select
from videx_collector.credentials import KeyStore
from videx_collector.hashing import FileChangedError, LocalSnapshot, hash_file
from videx_collector.renaming import destination_occupied, destination_problem, rename_no_replace


def test_hash_matches_blake3(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"videx" * 1000)
    result = hash_file(path)
    assert result.fingerprint.full_hash == blake3.blake3(b"videx" * 1000).hexdigest()
    assert result.fingerprint.byte_size == 5000
    assert result.snapshot.matches(path)


def test_hash_detects_change_during_read(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x" * 100)

    changed: list[bool] = []

    def mutate(done: int, total: int) -> None:
        del done, total
        if not changed:
            changed.append(True)
            with path.open("ab") as handle:
                handle.write(b"more")

    with pytest.raises(FileChangedError):
        hash_file(path, progress=mutate)


def test_snapshot_detects_modification(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    snap = LocalSnapshot.of(path)
    os.utime(path, ns=(snap.mtime_ns + 5_000_000_000, snap.mtime_ns + 5_000_000_000))
    assert not snap.matches(path)
    path.unlink()
    assert not snap.matches(path)


@pytest.mark.parametrize(
    ("name", "platform", "ok"),
    [
        ("show [1080p].mkv", "win32", True),
        ("bad:name.mkv", "win32", False),
        ("trailing.", "win32", False),
        ("CON.mkv", "win32", False),
        ("con .txt", "win32", False),
        ("bad:name.mkv", "linux", True),
        ("a" * 256, "linux", False),
        ("é" * 128, "linux", False),
        ("é" * 128, "win32", True),
        ("a/b", "linux", False),
    ],
)
def test_destination_validation(name: str, platform: str, ok: bool) -> None:
    assert (destination_problem(name, platform) is None) == ok


def test_rename_never_overwrites(tmp_path: Path) -> None:
    src, dst = tmp_path / "a.mkv", tmp_path / "b.mkv"
    src.write_bytes(b"a")
    dst.write_bytes(b"b")
    assert destination_occupied(src, dst)
    with pytest.raises(FileExistsError):
        rename_no_replace(src, dst)
    assert dst.read_bytes() == b"b" and src.exists()
    dst.unlink()
    rename_no_replace(src, dst)
    assert dst.read_bytes() == b"a" and not src.exists()


def test_select_files_and_folders(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.mkv").write_bytes(b"1")
    (tmp_path / "notes.txt").write_bytes(b"1")
    (tmp_path / "sub" / "b.mp4").write_bytes(b"1")
    flat = select([tmp_path], include_subfolders=False).files
    assert [p.name for p in flat] == ["a.mkv"]
    deep = select([tmp_path, tmp_path / "notes.txt"], include_subfolders=True).files
    assert sorted(p.name for p in deep) == ["a.mkv", "b.mp4", "notes.txt"]


def test_folders_contribute_misnamed_videos(tmp_path: Path) -> None:
    for name in ("a.VID", "b.mp4", "notes.txt"):
        (tmp_path / name).write_bytes(b"1")
    selection = select([tmp_path], include_subfolders=False)
    assert [p.name for p in selection.files] == ["a.VID", "b.mp4"] and selection.left_out == 1


def test_a_cancelled_selection_stops_looking(tmp_path: Path) -> None:
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        (tmp_path / name).write_bytes(b"1")
    asked: list[None] = []

    def after_two() -> bool:
        asked.append(None)
        return len(asked) > 2

    assert select([tmp_path / "a.mkv", tmp_path], False, after_two).files == [tmp_path / "a.mkv"]
    assert len(asked) <= 5  # Not once for every file left.


def test_base_url_normalization() -> None:
    assert normalize_base_url(" https://videx.lan/ ") == "https://videx.lan"
    assert normalize_base_url("http://192.168.1.10:8000") == "http://192.168.1.10:8000"
    with pytest.raises(ValueError, match="must start with http"):
        normalize_base_url("videx.lan")


def test_keystore_falls_back_to_session_only() -> None:
    backend: KeyringBackend = FailKeyring()
    store = KeyStore(backend=backend)
    assert not store.persistent
    assert store.save("k" * 40) is False
    assert store.load() == "k" * 40
    fresh = KeyStore(backend=backend)
    assert fresh.load() is None


def test_selection_reports_what_it_left_out(tmp_path: Path) -> None:
    empty = tmp_path / "Season 1"
    (empty / "Disc 1").mkdir(parents=True)
    (empty / "Disc 1" / "a.mkv").write_bytes(b"1")
    (empty / "cover.jpg").write_bytes(b"1")
    (tmp_path / "b.mp4").write_bytes(b"1")
    selection = select([empty, tmp_path / "b.mp4", tmp_path / "gone.mkv"], False)
    assert [p.name for p in selection.files] == ["b.mp4"]
    assert (selection.left_out, selection.missing, selection.unsearched) == (1, 1, [(empty, 1)])
    deep = select([empty], True)
    assert [p.name for p in deep.files] == ["a.mkv"] and deep.unsearched == []
