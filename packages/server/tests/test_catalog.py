import uuid
from typing import Any

from server_helpers import HASH_A, HASH_B, Api, error_code, fingerprint, technical


def make_video(api: Api, name: str = "Video", **extra: Any) -> int:
    video_id: int = api.mutate("POST", "/videos", name=name, **extra)["video_id"]
    return video_id


def make_file(api: Api, **extra: Any) -> int:
    extra.setdefault("filenames", ["file.mkv"])
    file_id: int = api.mutate("POST", "/files", **extra)["file_id"]
    return file_id


def test_retry_replays_original_acknowledgment(api: Api) -> None:
    op = str(uuid.uuid4())
    first = api.send("POST", "/videos", {"operation_id": op, "name": "A"})
    second = api.send("POST", "/videos", {"name": "A", "operation_id": op})
    assert first.headers["Idempotency-Replayed"] == "false"
    assert second.headers["Idempotency-Replayed"] == "true"
    assert first.json() == second.json()
    reused = api.send("POST", "/videos", {"operation_id": op, "name": "B"})
    assert reused.status_code == 409
    assert error_code(reused) == "operation_id_reused"
    assert api.get("/videos").json()["items"][0]["name"] == "A"
    assert len(api.get("/videos").json()["items"]) == 1


def test_route_target_changes_digest(api: Api) -> None:
    v1, v2 = make_video(api, "One"), make_video(api, "Two")
    op = str(uuid.uuid4())
    api.ok("PATCH", f"/videos/{v1}", {"operation_id": op, "expected_revision": 1, "notes": "x"})
    other = api.send(
        "PATCH", f"/videos/{v2}", {"operation_id": op, "expected_revision": 1, "notes": "x"}
    )
    assert error_code(other) == "operation_id_reused"


def test_revision_conflict_and_noop(api: Api) -> None:
    video = make_video(api)
    assert (
        api.mutate("PATCH", f"/videos/{video}", expected_revision=1, name="Video")["revision"] == 1
    )
    assert api.mutate("PATCH", f"/videos/{video}", expected_revision=1, name="New")["revision"] == 2
    stale = api.send(
        "PATCH", f"/videos/{video}", {"operation_id": str(uuid.uuid4()), "expected_revision": 1}
    )
    assert stale.status_code == 409
    assert error_code(stale) == "revision_conflict"
    assert stale.json()["error"]["details"]["current_revision"] == 2


def test_complete_fingerprints_unique_but_provisional_coexist(api: Api) -> None:
    make_file(api, fingerprint=fingerprint())
    duplicate = api.send(
        "POST",
        "/files",
        {"operation_id": str(uuid.uuid4()), "fingerprint": fingerprint(), "filenames": ["x.mkv"]},
    )
    assert error_code(duplicate) == "fingerprint_exists"
    partial = {"hash_algorithm": "blake3", "full_hash": HASH_B, "byte_size": None}
    a = make_file(api, fingerprint=partial)
    b = make_file(api, fingerprint=partial)
    assert a != b
    assert api.file(a)["is_provisional"] is True
    unassigned = api.get("/files", unassigned="true").json()["items"]
    assert len(unassigned) == 3


def test_provisional_fingerprint_edits(api: Api) -> None:
    partial = {"hash_algorithm": "blake3", "full_hash": HASH_A, "byte_size": None}
    file_id = make_file(api, fingerprint=partial)
    unchanged = api.mutate("PATCH", f"/files/{file_id}", expected_revision=1, fingerprint=partial)
    assert unchanged["revision"] == 1
    completing = api.send(
        "PATCH",
        f"/files/{file_id}",
        {"operation_id": str(uuid.uuid4()), "expected_revision": 1, "fingerprint": fingerprint()},
    )
    assert error_code(completing) == "invalid_action_state"
    assert "completion workflow" in completing.json()["error"]["message"]
    detail = api.file(file_id)
    assert detail["is_provisional"] is True
    assert detail["fingerprint"]["byte_size"] is None


def test_edit_cannot_remove_a_files_last_identity(api: Api) -> None:
    partial = {"hash_algorithm": "blake3", "full_hash": HASH_A, "byte_size": None}
    file_id = make_file(api, fingerprint=partial, filenames=[])
    cleared: dict[str, None] = {"hash_algorithm": None, "full_hash": None, "byte_size": None}
    response = api.send(
        "PATCH",
        f"/files/{file_id}",
        {"operation_id": str(uuid.uuid4()), "expected_revision": 1, "fingerprint": cleared},
    )
    assert response.status_code == 409
    assert error_code(response) == "insufficient_file_identity"
    detail = api.file(file_id)
    assert detail["revision"] == 1
    assert detail["fingerprint"]["full_hash"] == HASH_A


def test_technical_patch_without_primary_video_keeps_it(api: Api) -> None:
    file_id = make_file(api, fingerprint=fingerprint(), technical=technical())
    result = api.mutate(
        "PATCH", f"/files/{file_id}", expected_revision=1, technical={"container": "mp4"}
    )
    assert result["revision"] == 2
    detail = api.file(file_id)["technical"]
    assert detail["container"] == "mp4"
    assert detail["primary_video"]["width"] == 1920


def test_origins_shared_locator_with_separate_details(api: Api) -> None:
    url = "https://example.com/release?a=1&b=2"
    f1 = make_file(
        api, origins=[{"kind": "url", "value": url, "label": "One", "filenames": ["file.mkv"]}]
    )
    f2 = make_file(api, origins=[{"kind": "url", "value": f"  {url}  ", "notes": "Two"}])
    file1, file2 = api.file(f1), api.file(f2)
    assert file1["origins"][0]["origin_id"] == file2["origins"][0]["origin_id"]
    assert file1["origins"][0]["filenames"] == ["file.mkv"]
    assert (file2["origins"][0]["label"], file2["origins"][0]["notes"]) == (None, "Two")
    origin_id = file1["origins"][0]["origin_id"]
    api.mutate("PATCH", f"/files/{f1}/origins/{origin_id}", expected_revision=1, label="Changed")
    assert api.file(f2)["origins"][0]["label"] is None
    # Different casing or parameter order is a different locator.
    f3 = make_file(api, origins=[{"kind": "url", "value": "https://example.com/release?b=2&a=1"}])
    assert api.file(f3)["origins"][0]["origin_id"] != origin_id


def test_attach_conflicting_details_requires_edit(api: Api) -> None:
    file_id = make_file(api, origins=[{"kind": "website", "value": "Site", "label": "A"}])
    response = api.send(
        "POST",
        f"/files/{file_id}/origins",
        {
            "operation_id": str(uuid.uuid4()),
            "expected_revision": 1,
            "origin": {"kind": "website", "value": "Site", "label": "B"},
        },
    )
    assert error_code(response) == "origin_details_conflict"
    same = api.mutate(
        "POST",
        f"/files/{file_id}/origins",
        expected_revision=1,
        origin={"kind": "website", "value": "Site"},
    )
    assert same["revision"] == 1


def test_origin_correction_into_existing_association(api: Api) -> None:
    file_id = make_file(
        api,
        filenames=["a.mkv", "b.mkv"],
        origins=[
            {"kind": "website", "value": "Old", "filenames": ["a.mkv"]},
            {"kind": "website", "value": "New", "label": "keep?", "filenames": ["b.mkv"]},
        ],
    )
    detail = api.file(file_id)
    old = next(o for o in detail["origins"] if o["value"] == "Old")
    result = api.mutate(
        "POST",
        f"/files/{file_id}/origins/{old['origin_id']}/corrections",
        expected_revision=1,
        destination={"kind": "website", "value": "New"},
        label="Final",
        notes=None,
    )
    origins = api.file(file_id)["origins"]
    assert len(origins) == 1
    assert origins[0]["origin_id"] == result["origin_id"]
    assert origins[0]["label"] == "Final"
    assert origins[0]["filenames"] == ["a.mkv", "b.mkv"]


def test_removing_last_identity_is_blocked(api: Api) -> None:
    file_id = make_file(api, filenames=[], origins=[{"kind": "website", "value": "Only"}])
    origin_id = api.file(file_id)["origins"][0]["origin_id"]
    response = api.send(
        "DELETE",
        f"/files/{file_id}/origins/{origin_id}",
        {"operation_id": str(uuid.uuid4()), "expected_revision": 1},
    )
    assert error_code(response) == "insufficient_file_identity"
    assert len(api.file(file_id)["origins"]) == 1


def test_components_allow_repeats_and_reject_cycles(api: Api) -> None:
    a, b = make_video(api, "A"), make_video(api, "B")
    combined = make_video(
        api,
        "A+B",
        components=[
            {"component_video_id": a, "position": 0},
            {"component_video_id": b, "position": 1},
            {"component_video_id": a, "position": 2, "notes": "reprise"},
        ],
    )
    components = api.video(combined)["components"]
    assert [c["component_video_id"] for c in components] == [a, b, a]
    # Reorder while keeping occurrence IDs and notes.
    reordered = [
        {"id": components[2]["id"], "component_video_id": a, "position": 0},
        {"id": components[0]["id"], "component_video_id": a, "position": 1},
    ]
    api.mutate("PATCH", f"/videos/{combined}", expected_revision=1, components=reordered)
    after = api.video(combined)["components"]
    assert [c["id"] for c in after] == [components[2]["id"], components[0]["id"]]
    assert after[0]["notes"] == "reprise"
    # A is a clip of the combined video: combined → A → combined is a mixed cycle.
    response = api.send(
        "PATCH",
        f"/videos/{a}",
        {
            "operation_id": str(uuid.uuid4()),
            "expected_revision": 1,
            "clip_classification": "clip",
            "source_video_id": combined,
        },
    )
    assert error_code(response) == "cycle_detected"


def test_clip_source_requires_explicit_clearing(api: Api) -> None:
    source = make_video(api, "Source")
    clip = make_video(api, "Clip", clip_classification="clip", source_video_id=source)
    response = api.send(
        "PATCH",
        f"/videos/{clip}",
        {
            "operation_id": str(uuid.uuid4()),
            "expected_revision": 1,
            "clip_classification": "unknown",
        },
    )
    assert error_code(response) == "invalid_action_state"
    api.mutate(
        "PATCH",
        f"/videos/{clip}",
        expected_revision=1,
        clip_classification="unknown",
        source_video_id=None,
    )
    missing = api.get("/videos", source_missing="true").json()["items"]
    assert missing == []


def test_parent_limits_and_file_cycles(api: Api) -> None:
    p1, p2 = make_file(api), make_file(api)
    child = make_file(api, derivation_type="assembly", parent_file_ids=[p1, p2])
    response = api.send(
        "PATCH",
        f"/files/{child}",
        {"operation_id": str(uuid.uuid4()), "expected_revision": 1, "derivation_type": "reencode"},
    )
    assert error_code(response) == "parent_limit_exceeded"
    no_type = api.send(
        "POST",
        "/files",
        {"operation_id": str(uuid.uuid4()), "filenames": ["x"], "parent_file_ids": [p1]},
    )
    assert error_code(no_type) == "parent_limit_exceeded"
    cycle = api.send(
        "PATCH",
        f"/files/{p1}",
        {
            "operation_id": str(uuid.uuid4()),
            "expected_revision": 1,
            "derivation_type": "reencode",
            "parent_file_ids": [child],
        },
    )
    assert error_code(cycle) == "cycle_detected"


def test_file_cycle_through_several_generations_reports_its_path(api: Api) -> None:
    root = make_file(api)
    middle = make_file(api, derivation_type="reencode", parent_file_ids=[root])
    leaf = make_file(api, derivation_type="reencode", parent_file_ids=[middle])
    cycle = api.send(
        "PATCH",
        f"/files/{root}",
        {
            "operation_id": str(uuid.uuid4()),
            "expected_revision": 1,
            "derivation_type": "other_unknown",
            "parent_file_ids": [leaf],
        },
    )
    assert error_code(cycle) == "cycle_detected"
    # Child → parent edges: root → leaf → middle → root.
    assert cycle.json()["error"]["details"]["cycle"] == [root, leaf, middle, root]
    # Unchanged parent links skip the check; other edits still save.
    api.ok(
        "PATCH",
        f"/files/{leaf}",
        {"operation_id": str(uuid.uuid4()), "expected_revision": 1, "parent_file_ids": [middle]},
    )


def test_blocked_deletion_and_permanent_video_numbers(api: Api) -> None:
    video = make_video(api)
    file_id = make_file(api, video_id=video)
    blocked = api.send(
        "DELETE", f"/videos/{video}", {"operation_id": str(uuid.uuid4()), "expected_revision": 1}
    )
    assert error_code(blocked) == "delete_blocked"
    assert blocked.json()["error"]["details"]["dependencies"] == [
        {"kind": "assigned_file", "id": file_id, "occurrence_id": None}
    ]
    api.mutate("PATCH", f"/files/{file_id}", expected_revision=1, video_id=None)
    op = str(uuid.uuid4())
    api.ok("DELETE", f"/videos/{video}", {"operation_id": op, "expected_revision": 1})
    replay = api.send("DELETE", f"/videos/{video}", {"operation_id": op, "expected_revision": 1})
    assert replay.status_code == 200 and replay.headers["Idempotency-Replayed"] == "true"
    missing = api.send(
        "DELETE", f"/videos/{video}", {"operation_id": str(uuid.uuid4()), "expected_revision": 1}
    )
    assert missing.status_code == 404
    assert make_video(api, "Next") == video + 1


def test_references_list_what_blocks_deletion(api: Api) -> None:
    video = make_video(api)
    first, second = make_file(api, video_id=video), make_file(api, video_id=video)
    clip = api.mutate(
        "POST", "/videos", name="Clip", clip_classification="clip", source_video_id=video
    )["video_id"]
    # The video twice in one compilation: two references with an occurrence ID each.
    components = [{"component_video_id": video, "position": n, "notes": None} for n in (0, 1)]
    whole = api.mutate("POST", "/videos", name="Whole", components=components)["video_id"]
    one, two = (x["id"] for x in api.video(whole)["components"])
    expected = [
        ("assigned_file", first, None),
        ("assigned_file", second, None),
        ("clip_source", clip, None),
        ("component", whole, one),
        ("component", whole, two),
    ]

    def listed(items: list[dict[str, Any]], owner: str) -> list[tuple[str, int, int | None]]:
        return [(x["kind"], x[owner], x["occurrence_id"]) for x in items]

    path = f"/videos/{video}/references"
    assert listed(api.get(path).json()["items"], "owner_id") == expected
    paged: list[tuple[str, int, int | None]] = []
    cursor: str | None = None
    for _ in expected:
        params: dict[str, Any] = {"limit": 1} if cursor is None else {"limit": 1, "cursor": cursor}
        page = api.get(path, **params).json()
        paged += listed(page["items"], "owner_id")
        cursor = page["next_cursor"]
    assert paged == expected and cursor is None

    blocked = api.send(
        "DELETE", f"/videos/{video}", {"operation_id": str(uuid.uuid4()), "expected_revision": 1}
    )
    details = blocked.json()["error"]["details"]
    assert listed(details["dependencies"], "id") == expected
    assert details["dependency_count"] == 5 and details["truncated"] is False


def test_file_delete_blocked_by_children(api: Api) -> None:
    parent = make_file(api)
    child = make_file(api, derivation_type="reencode", parent_file_ids=[parent])
    blocked = api.send(
        "DELETE", f"/files/{parent}", {"operation_id": str(uuid.uuid4()), "expected_revision": 1}
    )
    assert blocked.json()["error"]["details"]["dependencies"] == [
        {"kind": "child_file", "id": child, "occurrence_id": None}
    ]
    api.mutate("DELETE", f"/files/{child}", expected_revision=1)
    api.mutate("DELETE", f"/files/{parent}", expected_revision=1)


def test_pagination_cursors(api: Api) -> None:
    ids = [make_video(api, f"V{i}") for i in range(5)]
    first = api.get("/videos", limit=2).json()
    assert [v["id"] for v in first["items"]] == ids[:2]
    second = api.get("/videos", limit=2, cursor=first["next_cursor"]).json()
    assert [v["id"] for v in second["items"]] == ids[2:4]
    mismatched = api.get("/videos", limit=2, q="V", cursor=first["next_cursor"])
    assert error_code(mismatched) == "invalid_cursor"


def test_metadata_patch_and_assessment(api: Api) -> None:
    file_id = make_file(api, fingerprint=fingerprint(), technical=technical())
    api.mutate(
        "PATCH",
        f"/files/{file_id}",
        expected_revision=1,
        technical={
            "duration_us": 5,
            "primary_video": {
                "video_codec": None,
                "width": None,
                "height": None,
                "scan_type": None,
            },
        },
    )
    detail = api.file(file_id)
    assert detail["technical"]["duration_us"] == 5
    assert detail["technical"]["container"] == "matroska"
    assert detail["technical"]["primary_video"]["width"] is None
    complete_change = api.send(
        "PATCH",
        f"/files/{file_id}",
        {
            "operation_id": str(uuid.uuid4()),
            "expected_revision": 2,
            "fingerprint": fingerprint(HASH_B),
        },
    )
    assert error_code(complete_change) == "invalid_action_state"
    result = api.mutate(
        "POST", f"/files/{file_id}/assessment", expected_revision=2, assessment="rejected"
    )
    assert result == {"file_id": file_id, "revision": 3, "assessment": "rejected"}
    assert api.get("/files", assessment="rejected").json()["items"][0]["id"] == file_id
    assert api.file(file_id)["fingerprint"]["full_hash"] == HASH_A


def test_a_measured_video_stream_size_is_stored_without_review(api: Api) -> None:
    def collect(size: int | None) -> dict[str, Any]:
        body = {**technical(), "video_stream_bytes": size}
        return api.mutate(
            "POST", "/collections", fingerprint=fingerprint(), filename="A.mkv", technical=body
        )

    # A collector from before the field leaves it out.
    first = api.mutate(
        "POST", "/collections", fingerprint=fingerprint(), filename="A.mkv", technical=technical()
    )
    file_id = first["file_id"]
    assert api.file(file_id)["technical"]["video_stream_bytes"] is None
    # A later collection fills it, and a new measurement replaces it, never as a conflict.
    for size in (5_000, 6_000):
        assert collect(size)["revision"] == first["revision"] + size // 1_000 - 4
        assert api.file(file_id)["technical"]["video_stream_bytes"] == size
    # One that did not read the file keeps it.
    assert collect(None)["revision"] == first["revision"] + 2
    assert api.file(file_id)["technical"]["video_stream_bytes"] == 6_000
    deleted = api.mutate("DELETE", f"/files/{file_id}", expected_revision=first["revision"] + 2)
    assert deleted["deleted"]
