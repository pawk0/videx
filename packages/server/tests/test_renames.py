import uuid
from typing import Any

from server_helpers import HASH_A, Api, Clock, error_code, fingerprint, technical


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
