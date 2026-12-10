import uuid
from typing import Any

from server_helpers import Api, error_code
from test_collection_actions import action, commit


def video(api: Api, name: str, **extra: Any) -> int:
    video_id: int = api.mutate("POST", "/videos", name=name, **extra)["video_id"]
    return video_id


def merge_preview(api: Api, duplicate: int, survivor: int) -> dict[str, Any]:
    return action(
        api,
        "merge_video",
        duplicate_video_id=duplicate,
        survivor_video_id=survivor,
        same_video_confirmed=True,
    )


def blocker_codes(plan: dict[str, Any]) -> list[str]:
    return [b["code"] for b in plan["proposal"]["blockers"]]


def test_merge_moves_every_reference_and_fills_blanks(api: Api) -> None:
    source = video(api, "Source")
    survivor = video(api, "Video Title")
    duplicate = video(
        api,
        "Video Title (2024)",
        notes="dup notes",
        clip_classification="clip",
        source_video_id=source,
    )
    part = video(api, "Part")
    api.mutate(
        "PATCH",
        f"/videos/{duplicate}",
        expected_revision=1,
        components=[{"component_video_id": part, "position": 0, "notes": "intro"}],
    )
    files = [
        api.mutate("POST", "/files", filenames=[f"f{i}.mkv"], video_id=duplicate)["file_id"]
        for i in range(2)
    ]
    clip = video(api, "Clip", clip_classification="clip", source_video_id=duplicate)
    compilation = video(
        api,
        "Compilation",
        components=[
            {"component_video_id": duplicate, "position": 0},
            {"component_video_id": survivor, "position": 1},
        ],
    )

    plan = merge_preview(api, duplicate, survivor)
    assert plan["status"] == "ready", plan
    proposal = plan["proposal"]
    assert proposal["moved_file_ids"] == files
    assert proposal["redirected_clip_ids"] == [clip]
    assert [c["video_id"] for c in proposal["redirected_components"]] == [compilation]
    assert proposal["result"]["notes"] == "dup notes"
    assert proposal["result"]["clip_classification"] == "clip"
    assert proposal["result"]["source_video_id"] == source
    assert [w["code"] for w in plan["warnings"]] == ["identity_tag_stale"]

    result = commit(api, plan["preview_token"]).json()["result"]
    assert result["removed_video_id"] == duplicate
    assert result["survivor_video_id"] == survivor
    assert [f["file_id"] for f in result["changed_files"]] == files
    assert {v["video_id"] for v in result["changed_related_videos"]} == {clip, compilation}

    merged = api.video(survivor)
    assert merged["name"] == "Video Title"
    assert merged["notes"] == "dup notes"
    assert merged["clip_classification"] == "clip"
    assert merged["source_video_id"] == source
    assert [(c["component_video_id"], c["notes"]) for c in merged["components"]] == [
        (part, "intro")
    ]
    for file_id in files:
        assert api.file(file_id)["video_id"] == survivor
    assert api.video(clip)["source_video_id"] == survivor
    assert [c["component_video_id"] for c in api.video(compilation)["components"]] == [
        survivor,
        survivor,
    ]
    assert api.get(f"/videos/{duplicate}").status_code == 404


def test_identical_values_merge_without_conflict(api: Api) -> None:
    part = video(api, "Part")
    components = [{"component_video_id": part, "position": 0}]
    survivor = video(api, "A", notes="same", components=components)
    duplicate = video(api, "A (2024)", notes=" same ", components=components)
    plan = merge_preview(api, duplicate, survivor)
    assert plan["status"] == "ready", plan
    commit(api, plan["preview_token"])
    assert len(api.video(survivor)["components"]) == 1


def test_links_between_the_two_videos_block(api: Api) -> None:
    survivor = video(api, "A")
    duplicate = video(api, "B", clip_classification="clip", source_video_id=survivor)
    plan = merge_preview(api, duplicate, survivor)
    assert plan["status"] == "blocked"
    assert plan["preview_token"] is None
    assert blocker_codes(plan) == ["self_link"]
    # The other way round: the survivor is a clip of the duplicate.
    assert blocker_codes(merge_preview(api, survivor, duplicate)) == ["self_link"]

    other = video(api, "C")
    combined = video(api, "D", components=[{"component_video_id": other, "position": 0}])
    assert blocker_codes(merge_preview(api, other, combined)) == ["self_link"]


def test_conflicting_values_block(api: Api) -> None:
    s1, s2 = video(api, "S1"), video(api, "S2")
    survivor = video(api, "A", notes="one", clip_classification="clip", source_video_id=s1)
    duplicate = video(api, "B", notes="two", clip_classification="clip", source_video_id=s2)
    assert sorted(blocker_codes(merge_preview(api, duplicate, survivor))) == [
        "notes_conflict",
        "source_conflict",
    ]

    clip = video(api, "C", clip_classification="clip")
    not_clip = video(api, "D", clip_classification="not_clip")
    assert blocker_codes(merge_preview(api, clip, not_clip)) == ["classification_conflict"]

    p1, p2 = video(api, "P1"), video(api, "P2")
    x = video(api, "X", components=[{"component_video_id": p1, "position": 0}])
    y = video(api, "Y", components=[{"component_video_id": p2, "position": 0}])
    assert blocker_codes(merge_preview(api, x, y)) == ["components_conflict"]


def test_merge_that_would_create_cycle_blocks(api: Api) -> None:
    survivor = video(api, "A")
    middle = video(api, "M", components=[{"component_video_id": survivor, "position": 0}])
    duplicate = video(api, "B", components=[{"component_video_id": middle, "position": 0}])
    # survivor gains duplicate's component (middle), and middle already contains survivor.
    assert blocker_codes(merge_preview(api, duplicate, survivor)) == ["cycle_detected"]


def test_stale_preview_and_replay(api: Api) -> None:
    survivor = video(api, "A")
    duplicate = video(api, "B")
    plan = merge_preview(api, duplicate, survivor)
    api.mutate("POST", "/files", filenames=["late.mkv"], video_id=duplicate)
    stale = commit(api, plan["preview_token"])
    assert error_code(stale) == "preview_stale"

    plan = merge_preview(api, duplicate, survivor)
    operation_id = str(uuid.uuid4())
    first = commit(api, plan["preview_token"], operation_id)
    replay = commit(api, plan["preview_token"], operation_id)
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json() == first.json()


def test_merge_requires_two_videos_and_confirmation(api: Api) -> None:
    a = video(api, "A")
    same = api.send(
        "POST",
        "/action-previews",
        {
            "action": "merge_video",
            "parameters": {
                "duplicate_video_id": a,
                "survivor_video_id": a,
                "same_video_confirmed": True,
            },
        },
    )
    assert error_code(same) == "invalid_action_state"
    unconfirmed = api.send(
        "POST",
        "/action-previews",
        {
            "action": "merge_video",
            "parameters": {
                "duplicate_video_id": a,
                "survivor_video_id": a,
                "same_video_confirmed": False,
            },
        },
    )
    assert unconfirmed.status_code == 422
