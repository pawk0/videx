import os
from pathlib import Path

import pytest

from videx_collector.batch import Batch
from videx_collector.collecting import CollectedFile
from videx_collector.hashing import HashResult, LocalSnapshot
from videx_collector.lifecycle import SavedFile
from videx_collector.trashing import find_duplicates, trash_duplicates
from videx_contracts.api.previews import CollectionResult
from videx_contracts.common import Fingerprint


def fingerprint(content: bytes) -> Fingerprint:
    digit = "abcdef"[content[0] % 6]
    return Fingerprint(hash_algorithm="blake3", full_hash=digit * 64, byte_size=len(content))


def saved(path: Path, content: bytes, file_id: int) -> SavedFile:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return SavedFile(path, file_id, HashResult(fingerprint(content), LocalSnapshot.of(path)))


def saved_item(path: Path, content: bytes, file_id: int) -> CollectedFile:
    record = saved(path, content, file_id)
    item = CollectedFile(path, hashed=record.hashed)
    item.result = CollectionResult.model_validate(
        {"file_id": file_id, "created": True, "revision": 1}, strict=False
    )
    item.move_to("saved", "")
    return item


def test_each_set_of_identical_files_keeps_its_first_copy(tmp_path: Path) -> None:
    a1 = saved(tmp_path / "site-a" / "Show.mkv", b"1", 1)
    other = saved(tmp_path / "site-a" / "Other.mkv", b"2", 2)
    b1 = saved(tmp_path / "site-b" / "Show (1080p).mkv", b"1", 1)
    c1 = saved(tmp_path / "site-c" / "Show.mkv", b"1", 1)
    check = find_duplicates([a1, other, b1, c1])
    assert [(d.item, d.kept) for d in check.duplicates] == [(b1, a1), (c1, a1)]
    assert check.linked == 0


def test_selected_copies_are_trashed_and_an_unselected_one_kept(tmp_path: Path) -> None:
    a1 = saved(tmp_path / "a" / "x.mkv", b"1", 1)
    b1 = saved(tmp_path / "b" / "x.mkv", b"1", 1)
    c1 = saved(tmp_path / "c" / "x.mkv", b"1", 1)
    single = saved(tmp_path / "a" / "y.mkv", b"2", 2)
    # Selecting the first copy keeps the next one instead.
    check = find_duplicates([a1, b1, c1, single], {a1.path, single.path})
    assert [(d.item, d.kept) for d in check.duplicates] == [(a1, b1)]
    # All copies selected: the first one stays.
    check = find_duplicates([a1, b1, c1], {a1.path, b1.path, c1.path})
    assert [(d.item, d.kept) for d in check.duplicates] == [(b1, a1), (c1, a1)]
    # One selected copy without its twin in the selection still has the twin kept.
    check = find_duplicates([a1, b1], {b1.path})
    assert [(d.item, d.kept) for d in check.duplicates] == [(b1, a1)]


@pytest.mark.skipif(not hasattr(os, "link"), reason="needs hard links")
def test_hard_links_to_the_kept_copy_are_left_alone(tmp_path: Path) -> None:
    a1 = saved(tmp_path / "x.mkv", b"1", 1)
    link = tmp_path / "linked.mkv"
    os.link(a1.path, link)
    linked = SavedFile(link, 1, HashResult(a1.hashed.fingerprint, LocalSnapshot.of(link)))
    check = find_duplicates([a1, linked])
    assert check.duplicates == [] and check.linked == 1


def test_a_duplicate_stays_when_it_or_the_kept_copy_changed(tmp_path: Path) -> None:
    kept = saved(tmp_path / "a" / "x.mkv", b"1", 1)
    moved = saved(tmp_path / "b" / "x.mkv", b"1", 1)
    changed = saved(tmp_path / "c" / "x.mkv", b"1", 1)
    other_kept = saved(tmp_path / "a" / "y.mkv", b"2", 2)
    orphan = saved(tmp_path / "b" / "y.mkv", b"2", 2)
    check = find_duplicates([kept, moved, changed, other_kept, orphan])
    changed.path.write_bytes(b"11")
    other_kept.path.unlink()
    trashed: list[Path] = []

    def trash(path: Path) -> bool:
        trashed.append(path)
        return True

    handled: list[object] = []
    result = trash_duplicates(check.duplicates, trash, handled.append)
    assert handled == [1, 2, 3]
    assert trashed == [moved.path] and result.moved == {moved.path}
    first, second = result.problems
    assert first.startswith("x.mkv: the local file changed")
    assert second.startswith(f"y.mkv: the copy to keep, {other_kept.path}, changed")


def test_batch_finds_duplicates_among_saved_files_only(tmp_path: Path) -> None:
    batch = Batch()
    first = saved_item(tmp_path / "a" / "x.mkv", b"1", 1)
    second = saved_item(tmp_path / "b" / "x.mkv", b"1", 1)
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "x.mkv").write_bytes(b"1")
    unsaved = CollectedFile(tmp_path / "c" / "x.mkv")  # Not collected: never a duplicate.
    batch.items.extend([first, unsaved, second])
    [duplicate] = batch.duplicates([]).duplicates
    assert (duplicate.item.path, duplicate.kept.path) == (second.path, first.path)
    [duplicate] = batch.duplicates([first, unsaved]).duplicates
    assert (duplicate.item.path, duplicate.kept.path) == (first.path, second.path)
    assert batch.duplicates([unsaved]).duplicates == []
