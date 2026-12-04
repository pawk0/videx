"""Identification and collection batches (docs/API.md sections 4 and 6)."""

import uuid
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from server_helpers import HASH_A, HASH_B, Api, error_code, fingerprint, technical
from videx_contracts.api.previews import CollectionResult, CollectionSave
from videx_contracts.common import MAX_BATCH_ITEMS
from videx_server.db.models import File
from videx_server.errors import ApiError, server_busy
from videx_server.receipts import kinds
from videx_server.receipts.store import MutationOutcome
from videx_server.services import collection, matching
from videx_server.services.context import Services, bump

HASH_C = "c3" * 32


def save(**body: Any) -> dict[str, Any]:
    body.setdefault("operation_id", str(uuid.uuid4()))
    body.setdefault("fingerprint", fingerprint())
    body.setdefault("filename", "Example.mkv")
    return body


def batch(api: Api, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    data = api.ok("POST", "/collection-batches", {"items": items})
    result: list[dict[str, Any]] = data["items"]
    return result


# ---------------------------------------------------------------- identification


def test_identification_batch_matches_single_requests_and_loads_the_index_once(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    video_id = api.mutate("POST", "/videos", name="Show S01E04")["video_id"]
    api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(HASH_A),
        technical=technical(),
        filenames=["Show.S01E04.mkv"],
        video_id=video_id,
    )
    requests = [
        {"fingerprint": fingerprint(HASH_A), "filename": "Show.S01E04.mkv"},
        {"fingerprint": fingerprint(HASH_B), "filename": "Show S01E04 1080p.mkv"},
        {"fingerprint": fingerprint(HASH_C), "filename": "Unrelated.mkv"},
    ]
    singles = [api.ok("POST", "/identifications", r) for r in requests]

    loads: list[int] = []
    load_index = matching.load_index

    def counting(session: Any) -> matching.Index:
        loads.append(1)
        return load_index(session)

    monkeypatch.setattr(matching, "load_index", counting)
    result = api.ok("POST", "/identification-batches", {"items": requests})
    assert result["items"] == singles
    assert len(loads) == 1
    assert singles[0]["exact_match"]["video_id"] == video_id
    assert singles[1]["suggestions"][0]["id"] == video_id


def test_identification_batch_validates_its_size(api: Api) -> None:
    one = {"fingerprint": fingerprint(), "filename": "Example.mkv"}
    assert error_code(api.send("POST", "/identification-batches", {"items": []})) == (
        "validation_error"
    )
    too_many = {"items": [one] * (MAX_BATCH_ITEMS + 1)}
    assert error_code(api.send("POST", "/identification-batches", too_many)) == ("validation_error")
    bad = {"items": [one, {"fingerprint": fingerprint(), "filename": "a/b.mkv"}]}
    assert error_code(api.send("POST", "/identification-batches", bad)) == "validation_error"


# ---------------------------------------------------------------- collection


def test_collection_batch_reports_each_item_and_keeps_the_others(api: Api) -> None:
    existing = save(technical=technical(codec="h264"))
    [first] = batch(api, [existing])
    assert first["status"] == "saved" and first["replayed"] is False
    file_id = first["acknowledgment"]["result"]["file_id"]

    new = save(fingerprint=fingerprint(HASH_B), filename="New.mkv")
    conflicting = save(filename="Renamed.mkv", technical=technical(codec="hevc"))
    other = save(fingerprint=fingerprint(HASH_C), filename="Other.mkv")
    saved, review, after = batch(api, [new, conflicting, other])

    assert saved["status"] == "saved"
    assert saved["acknowledgment"]["operation_id"] == new["operation_id"]
    assert saved["acknowledgment"]["operation_kind"] == "collection.save.v1"
    assert saved["acknowledgment"]["result"]["created"] is True
    assert review["status"] == "error" and review["http_status"] == 409
    assert review["error"]["code"] == "collection_review_required"
    assert review["error"]["details"]["file_id"] == file_id
    assert after["status"] == "saved"
    # The conflicting encounter saved nothing; the items after it were still saved.
    assert api.file(file_id)["filenames"] == ["Example.mkv"]
    assert api.file(after["acknowledgment"]["result"]["file_id"])["filenames"] == ["Other.mkv"]


def test_collection_batch_items_share_receipts_with_single_saves(api: Api) -> None:
    single = save(filename="Single.mkv")
    response = api.send("POST", "/collections", single)
    assert response.status_code == 200
    batched = save(fingerprint=fingerprint(HASH_B))

    replay, first = batch(api, [single, batched])
    assert replay["status"] == "saved" and replay["replayed"] is True
    assert replay["acknowledgment"] == response.json()
    assert first["replayed"] is False

    # Resending a batched item alone (after a lost batch response) replays it too.
    again = api.send("POST", "/collections", batched)
    assert again.headers["Idempotency-Replayed"] == "true"
    assert again.json() == first["acknowledgment"]

    # Each item keeps its own receipt check.
    reused = dict(batched, filename="Changed.mkv")
    [conflict] = batch(api, [reused])
    assert conflict["error"]["code"] == "operation_id_reused"


def test_collection_batch_validates_the_whole_request(api: Api) -> None:
    item = save()
    duplicate = {"items": [item, dict(item, filename="Other.mkv")]}
    assert error_code(api.send("POST", "/collection-batches", duplicate)) == "validation_error"
    assert error_code(api.send("POST", "/collection-batches", {"items": []})) == (
        "validation_error"
    )
    too_many = {"items": [save() for _ in range(MAX_BATCH_ITEMS + 1)]}
    assert error_code(api.send("POST", "/collection-batches", too_many)) == "validation_error"
    # Nothing was saved by a rejected batch.
    assert api.get("/files").json()["items"] == []


def test_collection_batch_commits_its_items_in_one_transaction(
    api: Api, services: Services
) -> None:
    [first] = batch(api, [save(technical=technical(codec="h264"))])
    assert first["status"] == "saved"
    writes: list[object] = []
    event.listen(services.database.write_engine, "begin", writes.append)

    items = [
        save(fingerprint=fingerprint(HASH_B), filename="New.mkv"),
        save(filename="Conflicting.mkv", technical=technical(codec="hevc")),
        save(fingerprint=fingerprint(HASH_C), filename="Other.mkv"),
    ]
    statuses = [item["status"] for item in batch(api, items)]
    assert statuses == ["saved", "error", "saved"]
    assert len(writes) == 1


def test_collection_batch_counts_revisions_per_item(api: Api) -> None:
    [first] = batch(api, [save(filename="A.mkv", technical=technical(codec="h264"))])
    file_id = first["acknowledgment"]["result"]["file_id"]
    revision = first["acknowledgment"]["result"]["revision"]

    added_b, refused, added_c = batch(
        api,
        [
            save(filename="B.mkv"),
            save(filename="X.mkv", technical=technical(codec="hevc")),
            save(filename="C.mkv"),
        ],
    )
    # Two changes to one file in one transaction still get a revision each, and the refused
    # item in between uses none.
    assert added_b["acknowledgment"]["result"]["revision"] == revision + 1
    assert refused["error"]["code"] == "collection_review_required"
    assert added_c["acknowledgment"]["result"]["revision"] == revision + 2
    stored = api.file(file_id)
    assert stored["revision"] == revision + 2
    assert sorted(stored["filenames"]) == ["A.mkv", "B.mkv", "C.mkv"]


def test_a_refused_command_rolls_back_alone(api: Api, services: Services) -> None:
    [first] = batch(api, [save()])
    file_id = first["acknowledgment"]["result"]["file_id"]
    revision = first["acknowledgment"]["result"]["revision"]

    def touch(session: Session, command: CollectionSave) -> CollectionResult:
        file = session.get_one(File, file_id)
        bump(session, file)
        file.notes = command.filename
        session.flush()
        if command.filename == "Refused.mkv":
            raise ApiError(409, "refused", "Refused after writing.")
        return CollectionResult(file_id=file.id, revision=file.revision, created=False)

    refused_command = CollectionSave.model_validate(save(filename="Refused.mkv"))
    kept_command = CollectionSave.model_validate(save(filename="Kept.mkv"))
    refused, kept = services.mutate_many(
        kinds.COLLECTION_SAVE, [refused_command, kept_command], touch
    )
    assert isinstance(refused, ApiError) and refused.code == "refused"
    assert isinstance(kept, MutationOutcome)
    assert kept.result(CollectionResult).revision == revision + 1
    stored = api.file(file_id)
    assert stored["revision"] == revision + 1
    assert stored["notes"] == "Kept.mkv"
    # The refused command left no receipt: sent again, it runs again rather than replaying.
    [again] = services.mutate_many(kinds.COLLECTION_SAVE, [refused_command], touch)
    assert isinstance(again, ApiError) and again.code == "refused"


def test_collection_batch_falls_back_to_one_transaction_per_item(
    api: Api, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    save_unreviewed = collection.save_unreviewed

    def broken(session: Any, command: Any, now: Any) -> Any:
        if command.filename == "Broken.mkv":
            raise RuntimeError("boom")
        return save_unreviewed(session, command, now)

    monkeypatch.setattr(collection, "save_unreviewed", broken)
    fine = save(fingerprint=fingerprint(HASH_B), filename="Fine.mkv")
    broken_item = save(filename="Broken.mkv")
    saved, failed = batch(api, [fine, broken_item])
    assert failed == {
        "status": "error",
        "http_status": 500,
        "error": {
            "code": "internal_error",
            "message": "An internal error occurred; retry the same request.",
            "details": {},
            "retryable": True,
        },
    }
    # The shared transaction was rolled back, so the item before the failure was saved anew
    # in its own transaction rather than replayed.
    assert saved["status"] == "saved" and saved["replayed"] is False
    assert "a collection batch failed; saving its items one at a time" in caplog.text
    assert "unhandled error in a collection batch item" in caplog.text
    # No receipt survived the failed item: the same command succeeds once the fault is gone.
    monkeypatch.setattr(collection, "save_unreviewed", save_unreviewed)
    retried_fine, retried = batch(api, [fine, broken_item])
    assert retried_fine["replayed"] is True
    assert retried["status"] == "saved" and retried["replayed"] is False


def test_collection_batch_is_refused_whole_when_the_server_is_busy(
    api: Api, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(*_args: object) -> object:
        raise server_busy()

    monkeypatch.setattr(services, "mutate_many", busy)
    response = api.send("POST", "/collection-batches", {"items": [save()]})
    assert response.status_code == 503
    assert error_code(response) == "server_busy"
    assert api.get("/files").json()["items"] == []
