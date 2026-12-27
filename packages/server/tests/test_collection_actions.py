import uuid
from typing import Any

from server_helpers import HASH_A, HASH_B, Api, Clock, error_code, fingerprint, technical
from videx_server.db.models import FileAddition
from videx_server.services.context import Services


def collect(api: Api, **body: Any) -> Any:
    body.setdefault("operation_id", str(uuid.uuid4()))
    body.setdefault("fingerprint", fingerprint())
    body.setdefault("filename", "Example.mkv")
    return api.send("POST", "/collections", body)


def preview(api: Api, path: str, body: dict[str, Any]) -> dict[str, Any]:
    response = api.send("POST", path, body)
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


def action(
    api: Api, name: str, resolutions: list[Any] | None = None, **params: Any
) -> dict[str, Any]:
    return preview(
        api,
        "/action-previews",
        {"action": name, "parameters": params, "resolutions": resolutions or []},
    )


def commit(api: Api, token: str, operation_id: str | None = None) -> Any:
    return api.send(
        "POST",
        "/actions",
        {"operation_id": operation_id or str(uuid.uuid4()), "preview_token": token},
    )


# ---------------------------------------------------------------- collection


def test_collection_creates_then_reuses_preserving_assessment(api: Api) -> None:
    origin = {"origin": {"kind": "website", "value": "Site"}, "associate_filename": True}
    first = collect(api, technical=technical(), origins=[origin]).json()
    assert first["result"]["created"] is True
    file_id = first["result"]["file_id"]
    api.mutate("POST", f"/files/{file_id}/assessment", expected_revision=1, assessment="rejected")
    second = collect(api, filename="Other name.mkv", technical=technical(), origins=[origin]).json()
    assert second["result"] == {"file_id": file_id, "revision": 3, "created": False}
    detail = api.file(file_id)
    assert detail["assessment"] == "rejected"
    assert detail["filenames"] == ["Example.mkv", "Other name.mkv"]
    assert detail["origins"][0]["filenames"] == ["Example.mkv", "Other name.mkv"]
    # Repeat with nothing new: no revision change.
    third = collect(api, filename="Other name.mkv").json()
    assert third["result"]["revision"] == 3


def test_file_keeps_the_date_it_was_first_collected(
    api: Api, services: Services, clock: Clock
) -> None:
    file_id = collect(api).json()["result"]["file_id"]
    first_collected = clock.now

    def added() -> tuple[Any, bool] | None:
        with services.database.read() as session:
            row = session.get(FileAddition, file_id)
            return None if row is None else (row.added_at, row.estimated)

    assert added() == (first_collected, False)
    clock.advance(days=1)
    assert collect(api, filename="Other name.mkv").json()["result"]["revision"] == 2
    assert added() == (first_collected, False)
    api.mutate("DELETE", f"/files/{file_id}", expected_revision=2)
    assert added() is None


def test_collection_conflict_saves_nothing_until_reviewed(api: Api) -> None:
    file_id = collect(api, technical=technical(codec="h264")).json()["result"]["file_id"]
    response = collect(api, filename="New.mkv", technical=technical(codec="hevc"))
    assert error_code(response) == "collection_review_required"
    conflict = response.json()["error"]["details"]["conflicts"][0]
    assert conflict["key"] == "/technical/primary_video"
    assert api.file(file_id)["filenames"] == ["Example.mkv"]

    collection = {
        "fingerprint": fingerprint(),
        "filename": "New.mkv",
        "technical": technical(codec="hevc"),
    }
    pending = preview(api, "/collection-previews", {"collection": collection})
    assert pending["status"] == "needs_resolution" and pending["preview_token"] is None
    ready = preview(
        api,
        "/collection-previews",
        {
            "collection": collection,
            "resolutions": [{"key": "/technical/primary_video", "choice": "incoming"}],
        },
    )
    assert ready["status"] == "ready"
    saved = collect(
        api,
        filename="New.mkv",
        technical=technical(codec="hevc"),
        preview_token=ready["preview_token"],
    )
    assert saved.status_code == 200, saved.text
    detail = api.file(file_id)
    assert detail["technical"]["primary_video"]["video_codec"] == "hevc"
    assert detail["filenames"] == ["Example.mkv", "New.mkv"]
    # The token cannot authorize a different collection.
    other = collect(
        api,
        filename="Else.mkv",
        technical=technical(codec="hevc"),
        preview_token=ready["preview_token"],
    )
    assert error_code(other) == "preview_action_mismatch"


def test_unknown_resolution_key_rejected(api: Api) -> None:
    response = api.send(
        "POST",
        "/collection-previews",
        {
            "collection": {"fingerprint": fingerprint(), "filename": "a.mkv"},
            "resolutions": [{"key": "/nope", "choice": "current"}],
        },
    )
    assert error_code(response) == "validation_error"


def test_provisional_completion_and_mismatch(api: Api) -> None:
    wrong = api.mutate(
        "POST",
        "/files",
        filenames=["a.mkv"],
        fingerprint={"hash_algorithm": None, "full_hash": None, "byte_size": 5},
    )["file_id"]
    blocked = preview(
        api,
        "/collection-previews",
        {
            "collection": {"fingerprint": fingerprint(), "filename": "a.mkv"},
            "complete_file_id": wrong,
        },
    )
    assert blocked["status"] == "blocked"
    assert blocked["proposal"]["blockers"][0]["code"] == "fingerprint_mismatch"
    api.mutate(
        "PATCH",
        f"/files/{wrong}",
        expected_revision=1,
        fingerprint={"hash_algorithm": None, "full_hash": None, "byte_size": None},
    )
    ready = preview(
        api,
        "/collection-previews",
        {
            "collection": {"fingerprint": fingerprint(), "filename": "a.mkv"},
            "complete_file_id": wrong,
        },
    )
    assert ready["status"] == "ready"
    saved = collect(api, filename="a.mkv", preview_token=ready["preview_token"]).json()
    assert saved["result"]["file_id"] == wrong
    assert api.file(wrong)["is_provisional"] is False


def test_completion_collision_requires_merge(api: Api) -> None:
    survivor = collect(api).json()["result"]["file_id"]
    provisional = api.mutate("POST", "/files", filenames=["p.mkv"])["file_id"]
    response = api.send(
        "POST",
        "/collection-previews",
        {
            "collection": {"fingerprint": fingerprint(), "filename": "p.mkv"},
            "complete_file_id": provisional,
        },
    )
    assert error_code(response) == "merge_required"
    assert response.json()["error"]["details"] == {
        "file_id": survivor,
        "provisional_file_id": provisional,
    }


# ---------------------------------------------------------------- replacement


def _family(api: Api) -> dict[str, int]:
    video = api.mutate("POST", "/videos", name="V")["video_id"]

    def file(name: str, **extra: Any) -> int:
        file_id: int = api.mutate("POST", "/files", filenames=[name], video_id=video, **extra)[
            "file_id"
        ]
        return file_id

    source = file("source", assessment="superseded")
    a = file("a", assessment="kept", derivation_type="reencode", parent_file_ids=[source])
    b = file("b", assessment="unreviewed", derivation_type="reencode", parent_file_ids=[source])
    download = file("download")
    return {"video": video, "source": source, "a": a, "b": b, "download": download}


def test_replace_with_download_rejects_superseded_source(api: Api) -> None:
    f = _family(api)
    api.mutate("POST", f"/files/{f['b']}/assessment", expected_revision=1, assessment="rejected")
    plan = action(api, "replace", old_file_id=f["a"], replacement_file_id=f["download"])
    assert plan["status"] == "ready"
    after = {c["file_id"]: c["after"] for c in plan["proposal"]["status_changes"]}
    assert after == {f["a"]: "rejected", f["download"]: "kept", f["source"]: "rejected"}
    result = commit(api, plan["preview_token"]).json()["result"]
    assert {c["file_id"] for c in result["changed_files"]} == set(after)


def test_replace_with_sibling_keeps_parent_superseded(api: Api) -> None:
    f = _family(api)
    plan = action(api, "replace", old_file_id=f["a"], replacement_file_id=f["b"])
    after = {c["file_id"]: c["after"] for c in plan["proposal"]["status_changes"]}
    assert after == {f["a"]: "rejected", f["b"]: "kept"}
    commit(api, plan["preview_token"])
    assert api.file(f["source"])["assessment"] == "superseded"


def test_replace_with_parent_keeps_parent(api: Api) -> None:
    f = _family(api)
    plan = action(api, "replace", old_file_id=f["a"], replacement_file_id=f["source"])
    after = {c["file_id"]: c["after"] for c in plan["proposal"]["status_changes"]}
    assert after == {f["a"]: "rejected", f["source"]: "kept"}


def test_new_sibling_invalidates_replacement_preview(api: Api) -> None:
    f = _family(api)
    api.mutate("POST", f"/files/{f['b']}/assessment", expected_revision=1, assessment="rejected")
    plan = action(api, "replace", old_file_id=f["a"], replacement_file_id=f["download"])
    api.mutate(
        "POST",
        "/files",
        filenames=["c"],
        video_id=f["video"],
        assessment="kept",
        derivation_type="reencode",
        parent_file_ids=[f["source"]],
    )
    response = commit(api, plan["preview_token"])
    assert error_code(response) == "preview_stale"
    assert api.file(f["a"])["assessment"] == "kept"


def test_preview_expiry_and_receipt_replay(api: Api, clock: Clock) -> None:
    f = _family(api)
    plan = action(api, "keep_encode_supersede_source", file_id=f["b"])
    op = str(uuid.uuid4())
    clock.advance(seconds=1799)
    first = commit(api, plan["preview_token"], op)
    assert first.status_code == 200
    clock.advance(seconds=1)
    replay = commit(api, plan["preview_token"], op)
    assert replay.status_code == 200 and replay.json() == first.json()
    expired = commit(api, plan["preview_token"])
    assert expired.status_code == 410 and error_code(expired) == "preview_expired"


def test_tampered_token_rejected(api: Api) -> None:
    f = _family(api)
    token: str = action(api, "keep_encode_supersede_source", file_id=f["b"])["preview_token"]
    head, kid, payload, sig = token.split(".")
    forged = ".".join([head, kid, payload, sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB")])
    assert error_code(commit(api, forged)) == "invalid_preview_token"


# ---------------------------------------------------------------- fingerprints and merge


def test_fingerprint_correction(api: Api) -> None:
    a = api.mutate("POST", "/files", filenames=["a"], fingerprint=fingerprint(HASH_A))["file_id"]
    api.mutate("POST", "/files", filenames=["b"], fingerprint=fingerprint(HASH_B))
    collision = api.send(
        "POST",
        "/action-previews",
        {
            "action": "correct_fingerprint",
            "parameters": {
                "file_id": a,
                "fingerprint": fingerprint(HASH_B),
                "same_bytes_confirmed": True,
            },
        },
    )
    assert error_code(collision) == "fingerprint_exists"
    plan = action(
        api,
        "correct_fingerprint",
        file_id=a,
        fingerprint=fingerprint(HASH_A, 999),
        same_bytes_confirmed=True,
    )
    op = str(uuid.uuid4())
    assert commit(api, plan["preview_token"], op).status_code == 200
    assert commit(api, plan["preview_token"], op).headers["Idempotency-Replayed"] == "true"
    assert api.file(a)["fingerprint"]["byte_size"] == 999


def _provisional(api: Api, name: str = "a.mkv", **partial: Any) -> int:
    known = {"hash_algorithm": None, "full_hash": None, "byte_size": None, **partial}
    file_id: int = api.mutate("POST", "/files", filenames=[name], fingerprint=known)["file_id"]
    return file_id


def test_fingerprint_completion(api: Api) -> None:
    file_id = _provisional(api, byte_size=1000)
    plan = action(
        api,
        "complete_fingerprint",
        file_id=file_id,
        fingerprint=fingerprint(HASH_A, 1000),
        same_file_confirmed=True,
    )
    assert plan["status"] == "ready"
    assert plan["proposal"] == {
        "file_id": file_id,
        "revision": 1,
        "before": {"hash_algorithm": None, "full_hash": None, "byte_size": 1000},
        "after": fingerprint(HASH_A, 1000),
        "blockers": [],
    }
    saved = commit(api, plan["preview_token"])
    assert saved.status_code == 200, saved.text
    assert saved.json()["operation_kind"] == "file.fingerprint.complete.v1"
    assert saved.json()["result"] == {"file_id": file_id, "revision": 2}
    assert api.file(file_id)["fingerprint"] == fingerprint(HASH_A, 1000)
    # The reviewed state is gone, so the same token cannot complete the record again.
    assert commit(api, plan["preview_token"]).status_code == 409


def test_fingerprint_completion_refused(api: Api) -> None:
    def complete(file_id: int, value: dict[str, Any]) -> Any:
        parameters = {"file_id": file_id, "fingerprint": value, "same_file_confirmed": True}
        return api.send(
            "POST",
            "/action-previews",
            {"action": "complete_fingerprint", "parameters": parameters},
        )

    # A known size that differs blocks the action.
    blocked = complete(_provisional(api, byte_size=5), fingerprint(HASH_A, 1000)).json()
    assert blocked["status"] == "blocked" and blocked["preview_token"] is None
    assert [b["code"] for b in blocked["proposal"]["blockers"]] == ["fingerprint_mismatch"]
    # A fingerprint another record has needs a merge.
    taken = collect(api).json()["result"]["file_id"]
    other = _provisional(api, "b.mkv")
    merge = complete(other, fingerprint())
    assert error_code(merge) == "merge_required"
    assert merge.json()["error"]["details"] == {"file_id": taken, "provisional_file_id": other}
    # A complete record has nothing to complete.
    assert error_code(complete(taken, fingerprint())) == "invalid_action_state"


def test_merge_provisional_into_complete(api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    survivor = collect(api, technical=technical()).json()["result"]["file_id"]
    provisional = api.mutate(
        "POST",
        "/files",
        filenames=["manual.mkv"],
        video_id=video,
        notes="manual notes",
        origins=[{"kind": "website", "value": "Site", "filenames": ["manual.mkv"]}],
    )["file_id"]
    child = api.mutate(
        "POST",
        "/files",
        filenames=["child"],
        derivation_type="reencode",
        parent_file_ids=[provisional],
    )["file_id"]
    plan = action(
        api,
        "merge_provisional",
        provisional_file_id=provisional,
        survivor_file_id=survivor,
        same_file_confirmed=True,
    )
    assert plan["status"] == "ready", plan
    result = commit(api, plan["preview_token"]).json()["result"]
    assert result["removed_file_id"] == provisional
    assert result["changed_related_files"][0]["file_id"] == child
    merged = api.file(survivor)
    assert merged["video_id"] == video and merged["notes"] == "manual notes"
    assert merged["filenames"] == ["Example.mkv", "manual.mkv"]
    assert merged["origins"][0]["filenames"] == ["manual.mkv"]
    assert api.file(child)["parent_file_ids"] == [survivor]
    assert api.get(f"/files/{provisional}").status_code == 404


def test_merge_conflict_and_cycle_blocker(api: Api) -> None:
    survivor = api.mutate("POST", "/files", filenames=["s"], fingerprint=fingerprint(), notes="A")[
        "file_id"
    ]
    provisional = api.mutate(
        "POST",
        "/files",
        filenames=["p"],
        notes="B",
        derivation_type="reencode",
        parent_file_ids=[survivor],
    )["file_id"]
    plan = action(
        api,
        "merge_provisional",
        provisional_file_id=provisional,
        survivor_file_id=survivor,
        same_file_confirmed=True,
    )
    assert plan["status"] == "blocked"
    codes = {b["code"] for b in plan["proposal"]["blockers"]}
    assert "cycle_detected" in codes
    assert any(c["key"] == "/notes" for c in plan["conflicts"])
    key = plan["proposal"]["parent_sets"][0]["key"]
    resolved = action(
        api,
        "merge_provisional",
        resolutions=[
            {"key": "/notes", "choice": "value", "value": "A + B"},
            {"key": key, "choice": "value", "value": []},
        ],
        provisional_file_id=provisional,
        survivor_file_id=survivor,
        same_file_confirmed=True,
    )
    assert resolved["status"] == "ready", resolved
    commit(api, resolved["preview_token"])
    assert api.file(survivor)["notes"] == "A + B"
    assert api.file(survivor)["parent_file_ids"] == []


def merge_preview(
    api: Api,
    provisional: int,
    survivor: int,
    resolutions: list[Any] | None = None,
    **extra: Any,
) -> Any:
    """The raw response, for merges that are rejected as well as planned."""
    params = {"provisional_file_id": provisional, "survivor_file_id": survivor}
    return api.send(
        "POST",
        "/action-previews",
        {
            "action": "merge_provisional",
            "parameters": {**params, "same_file_confirmed": True, **extra},
            "resolutions": resolutions or [],
        },
    )


def test_merge_rejects_records_that_cannot_merge(api: Api) -> None:
    survivor = api.mutate("POST", "/files", filenames=["s"], fingerprint=fingerprint())["file_id"]
    provisional = api.mutate("POST", "/files", filenames=["p"])["file_id"]
    other = api.mutate("POST", "/files", filenames=["o"])["file_id"]
    cases = [
        (provisional, provisional, "two different records"),
        (survivor, provisional, "Only a provisional record"),
        (provisional, other, "needs a complete fingerprint"),
    ]
    for removed, kept, message in cases:
        response = merge_preview(api, removed, kept)
        assert error_code(response) == "invalid_action_state", response.text
        assert message in response.json()["error"]["message"]
    collection = {"fingerprint": fingerprint(HASH_B), "filename": "p.mkv"}
    response = merge_preview(api, provisional, survivor, collection=collection)
    assert error_code(response) == "invalid_action_state"
    assert "collected fingerprint" in response.json()["error"]["message"]


def test_merge_blocked_by_a_contradicting_manual_fingerprint(api: Api) -> None:
    survivor = api.mutate("POST", "/files", filenames=["s"], fingerprint=fingerprint())["file_id"]
    provisional = api.mutate(
        "POST",
        "/files",
        filenames=["p"],
        fingerprint={"hash_algorithm": None, "full_hash": None, "byte_size": 5},
    )["file_id"]
    plan = merge_preview(api, provisional, survivor).json()
    assert plan["status"] == "blocked"
    assert [b["code"] for b in plan["proposal"]["blockers"]] == ["fingerprint_mismatch"]


def test_merge_parent_set_resolutions(api: Api) -> None:
    survivor = api.mutate("POST", "/files", filenames=["s"], fingerprint=fingerprint())["file_id"]
    provisional = api.mutate(
        "POST", "/files", filenames=["p"], derivation_type="reencode", parent_file_ids=[survivor]
    )["file_id"]
    blocked = merge_preview(api, provisional, survivor).json()
    assert [b["code"] for b in blocked["proposal"]["blockers"]] == ["cycle_detected"]
    key = blocked["proposal"]["parent_sets"][0]["key"]
    outside = merge_preview(
        api, provisional, survivor, resolutions=[{"key": key, "choice": "value", "value": [999]}]
    )
    assert error_code(outside) == "validation_error"
    current = merge_preview(
        api, provisional, survivor, resolutions=[{"key": key, "choice": "current"}]
    ).json()
    assert current["status"] == "ready", current
    assert current["proposal"]["parent_sets"][0]["proposed_parent_file_ids"] == []
    assert current["proposal"]["parent_sets"][0]["dropped_parent_file_ids"] == [survivor]


def test_merge_blocked_by_a_cycle_through_another_record(api: Api) -> None:
    survivor = api.mutate(
        "POST", "/files", filenames=["s"], fingerprint=fingerprint(), derivation_type="reencode"
    )["file_id"]
    middle = api.mutate(
        "POST", "/files", filenames=["m"], derivation_type="reencode", parent_file_ids=[survivor]
    )["file_id"]
    provisional = api.mutate(
        "POST", "/files", filenames=["p"], derivation_type="reencode", parent_file_ids=[middle]
    )["file_id"]
    plan = merge_preview(api, provisional, survivor).json()
    assert plan["status"] == "blocked", plan
    [blocker] = plan["proposal"]["blockers"]
    assert blocker["code"] == "cycle_detected" and "cycle" in blocker["details"]


def test_merge_blocked_by_too_many_parents(api: Api) -> None:
    first = api.mutate("POST", "/files", filenames=["a"])["file_id"]
    second = api.mutate("POST", "/files", filenames=["b"])["file_id"]
    survivor = api.mutate(
        "POST",
        "/files",
        filenames=["s"],
        fingerprint=fingerprint(),
        derivation_type="reencode",
        parent_file_ids=[first],
    )["file_id"]
    provisional = api.mutate(
        "POST", "/files", filenames=["p"], derivation_type="reencode", parent_file_ids=[second]
    )["file_id"]
    plan = merge_preview(api, provisional, survivor).json()
    assert plan["status"] == "blocked", plan
    [blocker] = plan["proposal"]["blockers"]
    assert blocker["code"] == "parent_limit_exceeded"
    assert plan["proposal"]["parent_sets"][0]["proposed_parent_file_ids"] == [first, second]
