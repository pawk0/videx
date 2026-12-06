import uuid
from typing import Any

from sqlalchemy import event

from server_helpers import HASH_A, HASH_B, Api, Clock, error_code, fingerprint, technical
from videx_contracts.common import MAX_BATCH_ITEMS
from videx_server.services.context import Services


def setup_file(api: Api, assessment: str = "kept") -> int:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    file_id: int = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(),
        technical=technical(),
        filenames=["Show.mkv"],
        video_id=video,
        assessment=assessment,
    )["file_id"]
    return file_id


def rename_preview(
    api: Api, file_id: int, current: str, restore: str | None = None
) -> dict[str, Any]:
    response = api.send(
        "POST",
        "/rename-previews",
        {
            "mode": "restore" if restore else "normal",
            "file_id": file_id,
            "fingerprint": fingerprint(),
            "current_filename": current,
            "restore_filename": restore,
        },
    )
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


def check(api: Api, token: str) -> Any:
    return api.send("POST", "/rename-checks", {"preview_token": token})


def report(api: Api, permit: str, event_id: str | None = None) -> Any:
    event = event_id or str(uuid.uuid4())
    return api.send(
        "POST",
        "/rename-reports",
        {
            "operation_id": event,
            "event_id": event,
            "execution_permit": permit,
            "completed_at": "2026-11-14T12:04:02Z",
        },
    )


def test_full_rename_flow_and_restore(api: Api) -> None:
    file_id = setup_file(api)
    plan = rename_preview(api, file_id, "Show.mkv")
    assert plan["status"] == "ready"
    new = plan["proposal"]["new_filename"]
    assert new == f"Show [1080p][x265][vx-v1-{HASH_A[:8]}].mkv"
    permit = check(api, plan["preview_token"]).json()["execution_permit"]
    event = str(uuid.uuid4())
    first = report(api, permit, event)
    assert first.status_code == 200, first.text
    assert report(api, permit, event).headers["Idempotency-Replayed"] == "true"
    events = api.get(f"/files/{file_id}/rename-events").json()["items"]
    assert len(events) == 1 and events[0]["new_filename"] == new
    assert set(api.file(file_id)["filenames"]) == {"Show.mkv", new}

    unchanged = rename_preview(api, file_id, new)
    assert unchanged["status"] == "unchanged" and unchanged["preview_token"] is None

    # Restoration works for a rejected file and survives assessment-only changes.
    restore = rename_preview(api, file_id, new, restore="Show.mkv")
    assert restore["status"] == "ready"
    revision = api.file(file_id)["revision"]
    api.mutate(
        "POST", f"/files/{file_id}/assessment", expected_revision=revision, assessment="rejected"
    )
    assert check(api, restore["preview_token"]).status_code == 200
    restorable = api.get(f"/files/{file_id}/restorable-filenames").json()["items"]
    assert [r["filename"] for r in restorable] == sorted(["Show.mkv", new])


def test_normal_rename_any_assessment_and_stale(api: Api) -> None:
    file_id = setup_file(api, assessment="unreviewed")
    plan = rename_preview(api, file_id, "Show.mkv")
    assert plan["status"] == "ready"
    assert "[vx-v" in plan["proposal"]["new_filename"]
    # Assessment does not affect the proposal, so changing it leaves the preview valid.
    api.mutate("POST", f"/files/{file_id}/assessment", expected_revision=1, assessment="rejected")
    assert check(api, plan["preview_token"]).status_code == 200
    api.mutate("PATCH", f"/files/{file_id}", expected_revision=2, video_id=None)
    assert error_code(check(api, plan["preview_token"])) == "preview_stale"
    blocked = rename_preview(api, file_id, "Show.mkv")
    assert blocked["status"] == "blocked"
    assert blocked["proposal"]["blockers"][0]["code"] == "video_unassigned"


def test_encountered_name_is_not_restorable(api: Api) -> None:
    file_id = setup_file(api)
    blocked = rename_preview(api, file_id, "x.mkv", restore="Show.mkv")
    assert blocked["proposal"]["blockers"][0]["code"] == "historical_filename_missing"


def test_report_after_expiry_and_eligibility_change(api: Api, clock: Clock) -> None:
    file_id = setup_file(api)
    plan = rename_preview(api, file_id, "Show.mkv")
    permit = check(api, plan["preview_token"]).json()["execution_permit"]
    clock.advance(minutes=45)
    assert error_code(check(api, plan["preview_token"])) == "preview_expired"
    api.mutate("POST", f"/files/{file_id}/assessment", expected_revision=1, assessment="rejected")
    assert report(api, permit).status_code == 200


def test_report_for_deleted_file(api: Api) -> None:
    file_id = setup_file(api)
    permit = check(api, rename_preview(api, file_id, "Show.mkv")["preview_token"]).json()[
        "execution_permit"
    ]
    api.mutate("DELETE", f"/files/{file_id}", expected_revision=1)
    assert error_code(report(api, permit)) == "rename_report_target_missing"


def test_preview_token_cannot_be_used_as_permit(api: Api) -> None:
    file_id = setup_file(api)
    token = rename_preview(api, file_id, "Show.mkv")["preview_token"]
    assert error_code(report(api, token)) == "invalid_preview_token"


def test_identification_hints(api: Api) -> None:
    file_id = setup_file(api)
    tagged = f"Show [vx-v1-{HASH_A[:8]}].mkv"
    result = api.send(
        "POST", "/identifications", {"fingerprint": fingerprint(), "filename": tagged}
    ).json()
    assert result["exact_match"]["id"] == file_id
    assert result["identity_hint"] == {"status": "consistent", "candidate_file_ids": [file_id]}
    other = api.send(
        "POST",
        "/identifications",
        {"fingerprint": fingerprint("cc" * 32), "filename": tagged},
    ).json()
    assert other["exact_match"] is None
    assert other["identity_hint"]["status"] == "conflicting"
    assert "suggestions" not in other
    with_metadata = {"fingerprint": fingerprint(), "filename": tagged, "technical": technical()}
    assert error_code(api.send("POST", "/identifications", with_metadata)) == "validation_error"
    hints = api.get("/identity-hints", hash_prefix=HASH_A[:8]).json()
    assert hints["verified"] is False and hints["candidates"][0]["id"] == file_id


# ---------------------------------------------------------------- preview batches


def preview_body(
    file_id: int, current: str, full_hash: str = HASH_A, restore: str | None = None
) -> dict[str, Any]:
    return {
        "mode": "restore" if restore else "normal",
        "file_id": file_id,
        "fingerprint": fingerprint(full_hash),
        "current_filename": current,
        "restore_filename": restore,
    }


def add_file(api: Api, video_id: int, full_hash: str, name: str) -> int:
    file_id: int = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(full_hash),
        technical=technical(),
        filenames=[name],
        video_id=video_id,
        assessment="kept",
    )["file_id"]
    return file_id


def test_preview_batch_answers_each_item_as_a_single_preview(api: Api) -> None:
    ready_id = setup_file(api)
    video_id = api.file(ready_id)["video_id"]
    other_id = add_file(api, video_id, HASH_B, "Other.mkv")
    items = [
        preview_body(ready_id, "Show.mkv"),
        preview_body(10_000, "Gone.mkv"),  # No such file: an error in its place.
        preview_body(ready_id, "x.mkv", restore="Show.mkv"),  # Blocked.
        preview_body(other_id, "Other.mkv", HASH_B),
        preview_body(other_id, "Other.mkv"),  # The wrong fingerprint: blocked.
    ]
    result = api.ok("POST", "/rename-preview-batches", {"items": items})["items"]
    assert [item["status"] for item in result] == [
        "previewed",
        "error",
        "previewed",
        "previewed",
        "previewed",
    ]
    missing = api.send("POST", "/rename-previews", items[1])
    assert result[1] == {
        "status": "error",
        "http_status": missing.status_code,
        "error": missing.json()["error"],
    }
    for item, batched in zip(items, result, strict=True):
        if batched["status"] != "previewed":
            continue
        single = api.ok("POST", "/rename-previews", item)
        preview = batched["preview"]
        assert (preview["status"], preview["proposal"], preview["warnings"]) == (
            single["status"],
            single["proposal"],
            single["warnings"],
        )
    assert [r["preview"]["status"] for r in (result[0], result[2], result[3], result[4])] == [
        "ready",
        "blocked",
        "ready",
        "blocked",
    ]
    # A batched preview's token is checked like a single one's.
    for ready in (result[0], result[3]):
        assert check(api, ready["preview"]["preview_token"]).status_code == 200


def test_preview_batch_validates_the_whole_request(api: Api) -> None:
    file_id = setup_file(api)
    one = preview_body(file_id, "Show.mkv")
    send = api.send
    assert error_code(send("POST", "/rename-preview-batches", {"items": []})) == (
        "validation_error"
    )
    too_many = {"items": [one] * (MAX_BATCH_ITEMS + 1)}
    assert error_code(send("POST", "/rename-preview-batches", too_many)) == "validation_error"
    invalid = {"items": [one, dict(one, mode="restore")]}
    assert error_code(send("POST", "/rename-preview-batches", invalid)) == "validation_error"


def test_preview_batch_loads_files_and_videos_together(api: Api, services: Services) -> None:
    first = setup_file(api)
    video_id = api.file(first)["video_id"]
    hashes = [HASH_A, HASH_B, "c3" * 32, "d4" * 32]
    ids = [first] + [add_file(api, video_id, h, f"{n}.mkv") for n, h in enumerate(hashes[1:])]
    statements: list[str] = []

    def record(*args: Any) -> None:
        statements.append(args[2])

    event.listen(services.database.read_engine, "before_cursor_execute", record)
    counts: list[int] = []
    for size in (1, 4):
        statements.clear()
        items = [preview_body(i, "Show.mkv", h) for i, h in zip(ids[:size], hashes, strict=False)]
        result = api.ok("POST", "/rename-preview-batches", {"items": items})["items"]
        assert all(r["preview"]["status"] == "ready" for r in result)
        counts.append(len(statements))
    # Each further item costs only its hash-prefix uniqueness query.
    assert counts[1] - counts[0] == 3
