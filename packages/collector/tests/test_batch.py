from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from videx_collector import batch as batch_module
from videx_collector import collecting
from videx_collector.batch import (
    Batch,
    BatchProgress,
    CollectJob,
    FileChecking,
    Refreshed,
    collect_batch,
    retry,
    unchanged_copies,
)
from videx_collector.client import ApiError, VidexClient
from videx_collector.collecting import CollectedFile, select
from videx_collector.hashing import HashResult, LocalSnapshot
from videx_collector.lifecycle import InvalidTransition, SavedFile
from videx_collector.renaming import RenameItem
from videx_contracts.api.previews import CollectionResult, CollectionSave
from videx_contracts.api.resources import IdentificationResult
from videx_contracts.common import UNKNOWN_TECHNICAL, Fingerprint

FINGERPRINT = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)


def saved_item(path: Path, file_id: int = 7) -> CollectedFile:
    path.write_bytes(b"1")
    item = CollectedFile(path, hashed=HashResult(FINGERPRINT, LocalSnapshot.of(path)))
    item.result = CollectionResult.model_validate(
        {"file_id": file_id, "created": True, "revision": 1}, strict=False
    )
    item.move_to("saved", "")
    return item


def test_collection_transitions_reject_impossible_changes(tmp_path: Path) -> None:
    item = CollectedFile(tmp_path / "a.mkv")
    item.move_to("uncertain", "")
    item.move_to("review", "")
    item.move_to("saved", "")
    with pytest.raises(InvalidTransition):
        item.move_to("queued", "")
    assert not item.collectable and not item.retryable
    failed = CollectedFile(tmp_path / "b.mkv")
    failed.move_to("failed", "x")
    assert failed.collectable
    with pytest.raises(InvalidTransition):
        failed.move_to("saved", "")
    # Every state has an entry; final states have none.
    assert set(collecting.TRANSITIONS) == set(collecting.TRANSITIONS["queued"]) | {"queued"}


def test_rename_transitions(tmp_path: Path) -> None:
    item = RenameItem(tmp_path / "a.mkv", 1, HashResult(FINGERPRINT, LocalSnapshot(0, 0, 1, 0)))
    item.move_to("ready", "")
    item.move_to("pending_report", "")
    assert not item.previewable
    with pytest.raises(InvalidTransition):
        item.reset()
    item.move_to("reported", "")
    with pytest.raises(InvalidTransition):
        item.move_to("pending_report", "")
    blocked = RenameItem(tmp_path / "b.mkv", 2, item.hashed)
    blocked.move_to("blocked", "no video")
    blocked.warnings.append("w")
    blocked.reset()
    assert blocked.state == "new" and blocked.warnings == [] and blocked.preview is None


def test_copies_do_not_share_changed_lists(tmp_path: Path) -> None:
    item = CollectedFile(tmp_path / "a.mkv", warnings=["w"])
    copy = item.copy()
    copy.warnings.append("x")
    copy.move_to("failed", "boom")
    assert item.warnings == ["w"] and item.state == "queued"
    rename = RenameItem(tmp_path / "a.mkv", 1, HashResult(FINGERPRINT, LocalSnapshot(0, 0, 1, 0)))
    other = rename.copy()
    other.warnings.append("x")
    assert rename.warnings == [] and other.hashed is rename.hashed


def test_client_closes_as_a_context_manager() -> None:
    http = httpx.Client()
    with VidexClient("http://example.test", "k" * 40, http=http) as client:
        assert isinstance(client, VidexClient)
    assert http.is_closed


def test_retry_changes_only_the_copy(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    item = CollectedFile(tmp_path / "a.mkv")
    item.move_to("uncertain", "")
    item.command = CollectionSave(
        operation_id="00000000-0000-4000-8000-000000000000",
        fingerprint=FINGERPRINT,
        filename="a.mkv",
        technical=UNKNOWN_TECHNICAL,
    )
    with VidexClient(
        "http://example.test", "k" * 40, http=httpx.Client(transport=httpx.MockTransport(handler))
    ) as client:
        result = retry(client, item.copy(), None)
    assert result is not item and result.state == "uncertain"
    assert result.command is item.command  # Resent unchanged, same operation ID.
    assert item.message == ""


def test_batch_lists_files_and_applies_results(tmp_path: Path) -> None:
    for name in ("a.mkv", "b.mkv", "notes.txt"):
        (tmp_path / name).write_bytes(b"1")
    batch = Batch()
    batch.add(select([tmp_path], include_subfolders=False))
    batch.add(select([tmp_path / "a.mkv"], include_subfolders=False))  # Already listed.
    assert [i.path.name for i in batch.items] == ["a.mkv", "b.mkv"]

    targets, job = batch.collect_job(None, [])
    assert targets == batch.items and job.paths == [i.path for i in targets]
    assert job.bytes_to_read() == [1, 1]
    assert job.bytes_to_read(lambda: True) == [0, 0]  # Cancelled: checks no more files.

    first = batch.items[0]
    updated = first.copy()
    updated.move_to("failed", "x")
    batch.replace(first, updated)
    assert batch.items[0] is updated and batch.counts() == {"failed": 1, "queued": 1}

    batch.remove([batch.items[1]])
    assert [i.path.name for i in batch.items] == ["a.mkv"]
    batch.clear()
    assert batch.items == []


def test_checking_what_to_read_reports_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [tmp_path / name for name in ("a.mkv", "b.mkv", "c.mkv")]
    for path in paths:
        path.write_bytes(b"1")
    job = CollectJob(paths, None, [])
    events: list[object] = []

    monkeypatch.setattr(batch_module, "CHECKING_INTERVAL", 3600)
    assert job.bytes_to_read(emit=events.append) == [1, 1, 1]
    assert events == [FileChecking(0, 3)]  # The rest came too soon after the first.

    events.clear()
    monkeypatch.setattr(batch_module, "CHECKING_INTERVAL", 0)
    assert job.bytes_to_read(emit=events.append) == [1, 1, 1]
    assert events == [FileChecking(0, 3), FileChecking(1, 3), FileChecking(2, 3)]

    events.clear()  # Cancelled during the first file: the others are neither checked nor reported.
    assert job.bytes_to_read(lambda: bool(events), events.append) == [1, 0, 0]
    assert events == [FileChecking(0, 3)]


def test_elapsed_time_leaves_out_checking_what_to_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    clock = 0.0

    def slow_size(_path: Path) -> int:
        nonlocal clock
        clock += 100  # A slow disk, while the files are checked.
        return 1

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    monkeypatch.setattr(batch_module, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(batch_module, "_size", slow_size)
    events: list[object] = []
    http = httpx.Client(transport=httpx.MockTransport(refuse))
    with VidexClient("http://example.test", "k" * 40, http=http) as client:
        job = CollectJob([tmp_path / "a.mkv"], None, [])
        collect_batch(client, job, events.append, lambda: False)
    assert clock == 100
    assert {e for e in events if isinstance(e, BatchProgress)} == {BatchProgress(1, 1, 0)}


def test_batch_rename_and_trash_inputs_use_saved_files_only(tmp_path: Path) -> None:
    batch = Batch()
    saved = saved_item(tmp_path / "a.mkv")
    batch.items.extend([saved, CollectedFile(tmp_path / "b.mkv")])
    [rename] = batch.rename_items([])  # Nothing selected: every saved file.
    assert (rename.file_id, rename.mode) == (7, "normal")
    assert batch.rename_items([batch.items[1]]) == []
    [trash] = batch.saved_files([saved])
    assert trash.file_id == 7

    rename.renamed_to = tmp_path / "a [vx-v1-aaaaaaaa].mkv"
    batch.sync_renamed([rename.copy()])
    assert saved.path == rename.renamed_to

    batch.drop_paths({saved.path})
    assert [i.path.name for i in batch.items] == ["b.mkv"]


def test_renames_are_followed_by_their_own_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch = Batch()
    # Two copies of file 7, renamed differently, and many other files.
    first, second = saved_item(tmp_path / "a.mkv"), saved_item(tmp_path / "b.mkv")
    others = [saved_item(tmp_path / f"{n}.mkv", n) for n in range(100, 150)]
    batch.items = [first, *others, second]
    renames = batch.rename_items([])
    for rename in renames:
        rename.renamed_to = rename.path.with_name(f"new {rename.path.name}")
    renames[1].renamed_to = None  # Not renamed after all.
    compared: list[None] = []
    original = RenameItem.renames

    def counting(rename: RenameItem, saved: SavedFile) -> bool:
        compared.append(None)
        return original(rename, saved)

    monkeypatch.setattr(RenameItem, "renames", counting)
    batch.sync_renamed(renames)
    assert [first.path.name, second.path.name] == ["new a.mkv", "new b.mkv"]
    assert second.message == "Renamed to new b.mkv"
    assert [i.path.name for i in others[:2]] == ["100.mkv", "new 101.mkv"]
    # Not every rename with every file, which froze the window after a long rename.
    assert len(compared) == 2 * 2 + 49


def test_batch_refresh_targets_and_results(tmp_path: Path) -> None:
    batch = Batch()
    item = saved_item(tmp_path / "a.mkv")
    batch.items.extend([item, CollectedFile(tmp_path / "b.mkv")])
    [target] = batch.refresh_targets()
    assert target.item is item and target.filename == "a.mkv"
    result = IdentificationResult.model_validate(
        {
            "exact_match": None,
            "identity_hint": {"status": "absent", "candidate_file_ids": []},
            "warnings": [],
        },
        strict=False,
    )
    batch.apply_refresh(Refreshed([(item, result)], []))
    assert item.identification is result


def test_merge_required_names_both_records_and_can_be_collected_again(tmp_path: Path) -> None:
    item = CollectedFile(tmp_path / "a.mkv")
    error = ApiError(409, "merge_required", "m", {"file_id": 3, "provisional_file_id": 9}, False)
    collecting._apply_save(item, error)
    assert item.state == "merge_required"
    assert "file #3 and provisional record #9" in item.message and "Collect again" in item.message
    # After the merge in the catalog, Collect sends the file again as a new item.
    assert item.collectable and not item.retryable
    batch = Batch()
    batch.items = [item]
    targets, _ = batch.collect_job(None, [])
    assert targets == [item]


def test_adding_counts_new_and_already_listed_files(tmp_path: Path) -> None:
    for name in ("a.mkv", "b.mkv"):
        (tmp_path / name).write_bytes(b"1")
    batch = Batch()
    first = batch.add(select([tmp_path / "a.mkv"], False))
    assert (first.added, first.already_listed) == (1, 0)
    second = batch.add(select([tmp_path], False))
    assert (second.added, second.already_listed) == (1, 1)
    assert [i.path.name for i in batch.items] == ["a.mkv", "b.mkv"]


def test_a_listed_copy_is_the_first_one_unchanged_since_hashing(tmp_path: Path) -> None:
    first, second, other = (saved_item(tmp_path / f"{n}.mkv", 7) for n in "abc")
    other.result = None  # Not known to be in the catalog.
    elsewhere = saved_item(tmp_path / "d.mkv", 8)
    batch = Batch()
    batch.items = [first, second, other, elsewhere]
    copies = batch.listed_copies([7])
    assert [c.path for c in copies] == [first.path, second.path]
    assert unchanged_copies(copies, lambda: False) == {7: first.path}
    first.path.write_bytes(b"22")
    assert unchanged_copies(copies, lambda: False) == {7: second.path}
    assert unchanged_copies(copies, lambda: True) == {}
