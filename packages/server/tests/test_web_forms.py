"""Browser forms that create, edit and delete records: what each saves, where it leads, and
what it refuses."""

import json
import re
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server_helpers import HASH_A, HASH_B, Api, fingerprint, technical
from test_web import sign_in

type Submit = Callable[..., Any]


@pytest.fixture
def submit(client: TestClient) -> Submit:
    """Post a form as a signed-in browser, with a new operation ID and the revision given."""
    csrf = sign_in(client)

    def post(path: str, revision: int | None = None, **fields: Any) -> Any:
        data = {"csrf_token": csrf, "operation_id": str(uuid.uuid4()), **fields}
        if revision is not None:
            data["expected_revision"] = str(revision)
        return client.post(path, data=data, follow_redirects=False)

    return post


def leads_to(response: Any, location: str) -> None:
    assert response.status_code == 303, response.text
    assert response.headers["location"] == location


def test_video_form_edits_every_field(submit: Submit, api: Api) -> None:
    source = api.mutate("POST", "/videos", name="Source")["video_id"]
    video = api.mutate("POST", "/videos", name="Old", notes="old")["video_id"]
    leads_to(
        submit(
            f"/videos/{video}/edit",
            1,
            name="New",
            notes="",
            clip_classification="clip",
            source_video_id=f"v{source} Source",
        ),
        f"/videos/{video}",
    )
    detail = api.video(video)
    assert (detail["name"], detail["notes"]) == ("New", None)
    assert (detail["clip_classification"], detail["source_video_id"]) == ("clip", source)
    # The page was loaded before that edit.
    stale = submit(f"/videos/{video}/edit", 1, name="Late", clip_classification="clip")
    assert stale.status_code == 409 and "revision_conflict" in stale.text


def test_components_form_adds_edits_reorders_and_removes(submit: Submit, api: Api) -> None:
    whole, a, b, c = (api.mutate("POST", "/videos", name=n)["video_id"] for n in "WABC")
    path = f"/videos/{whole}/components"

    def rows() -> list[tuple[int, int, str | None]]:
        found = api.video(whole)["components"]
        return [(x["component_video_id"], x["position"], x["notes"]) for x in found]

    # Blank rows are ignored, and a row without a position takes its place in the form.
    leads_to(
        submit(
            path,
            1,
            component_id=["", "", ""],
            component_video_id=[f"v{a} A", str(b), ""],
            position=["", "5", ""],
            component_notes=["first", "", ""],
        ),
        f"/videos/{whole}",
    )
    assert rows() == [(a, 0, "first"), (b, 5, None)]

    # Rows are matched by ID: one is moved and changed, one is left out, one is new.
    second = api.video(whole)["components"][1]["id"]
    leads_to(
        submit(
            path,
            2,
            component_id=[str(second), ""],
            component_video_id=[f"v{b}", f"v{c}"],
            position=["0", "1"],
            component_notes=["moved", "new"],
        ),
        f"/videos/{whole}",
    )
    assert rows() == [(b, 0, "moved"), (c, 1, "new")]
    assert api.video(whole)["components"][0]["id"] == second

    for wrong in (
        {"component_video_id": ["nothing"], "position": ["0"]},
        {"component_video_id": [str(a)], "position": ["first"]},
    ):
        refused = submit(path, 3, component_id=[""], component_notes=[""], **wrong)
        assert refused.status_code == 422
        assert "video numbers and positions must be whole numbers" in refused.text
    assert len(rows()) == 2


def test_deleting_leads_to_the_list(submit: Submit, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    file_id = api.mutate("POST", "/files", filenames=["a.mkv"])["file_id"]
    leads_to(submit(f"/videos/{video}/delete", 1), "/videos")
    leads_to(submit(f"/files/{file_id}/delete", 1), "/files")
    assert api.get(f"/videos/{video}").status_code == 404
    assert api.get(f"/files/{file_id}").status_code == 404


def test_origin_forms_attach_and_remove(submit: Submit, api: Api) -> None:
    file_id = api.mutate("POST", "/files", filenames=["a.mkv", "b.mkv"])["file_id"]
    page = f"/files/{file_id}"
    path = f"{page}/origins"
    leads_to(
        submit(path, 1, kind="website", value="Site", label="L", notes="N", filenames=["b.mkv"]),
        page,
    )
    [origin] = api.file(file_id)["origins"]
    assert (origin["kind"], origin["value"]) == ("website", "Site")
    assert (origin["label"], origin["notes"], origin["filenames"]) == ("L", "N", ["b.mkv"])
    # Blank details are left out rather than cleared, so attaching again does not conflict.
    leads_to(submit(path, 2, kind="website", value="Site", label="", notes=""), page)
    assert api.file(file_id)["origins"] == [origin]

    leads_to(submit(f"{path}/{origin['origin_id']}/remove", 2), page)
    assert api.file(file_id)["origins"] == []


def test_new_file_form(submit: Submit, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    made = submit(
        "/files",
        video_id=f"v{video} V",
        full_hash=HASH_A,
        byte_size="1000",
        assessment="kept",
        notes="n",
        flaws="",
        filenames="a.mkv\r\n\r\nb.mkv\r\n",
        origin_kind="url",
        origin_value="https://example.com/a",
    )
    file_id = int(made.headers["location"].removeprefix("/files/"))
    leads_to(made, f"/files/{file_id}")
    detail = api.file(file_id)
    assert detail["fingerprint"] == fingerprint(HASH_A, 1000)
    assert (detail["video_id"], detail["assessment"]) == (video, "kept")
    assert (detail["notes"], detail["flaws"]) == ("n", None)
    assert detail["filenames"] == ["a.mkv", "b.mkv"]
    assert [(o["kind"], o["value"]) for o in detail["origins"]] == [
        ("url", "https://example.com/a")
    ]

    # Without a hash or an assessment: a provisional file to review.
    made = submit("/files", full_hash="", byte_size="", filenames="c.mkv")
    detail = api.file(int(made.headers["location"].removeprefix("/files/")))
    assert detail["fingerprint"] == {"hash_algorithm": None, "full_hash": None, "byte_size": None}
    assert (detail["assessment"], detail["video_id"]) == ("unreviewed", None)

    refused = submit("/files", filenames="d.mkv", byte_size="big")
    assert refused.status_code == 422 and "byte_size: must be a whole number" in refused.text


def test_file_form_edits_every_field(submit: Submit, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    parents = [api.mutate("POST", "/files", filenames=[n])["file_id"] for n in ("p", "q")]
    file_id = api.mutate("POST", "/files", filenames=["a.mkv"])["file_id"]
    path = f"/files/{file_id}/edit"
    fields = {
        "video_id": str(video),
        "derivation_type": "assembly",
        "parent_file_ids": ", ".join(f"#{p}" for p in parents),
        "notes": "n",
        "flaws": "f",
        "duration_us": "120000000",
        "container": "matroska",
        "bitrate_bps": "5000",
        "video_codec": "hevc",
        "width": "1920",
        "height": "1080",
        "scan_type": "progressive",
    }
    # A provisional file's form also has its partial fingerprint.
    edited = submit(path, 1, **fields, provisional="1", full_hash="", byte_size="77")
    leads_to(edited, f"/files/{file_id}")
    detail = api.file(file_id)
    assert (detail["video_id"], detail["derivation_type"]) == (video, "assembly")
    assert detail["parent_file_ids"] == parents
    assert (detail["notes"], detail["flaws"]) == ("n", "f")
    assert detail["fingerprint"]["byte_size"] == 77
    assert detail["technical"]["bitrate_bps"] == 5000
    primary = technical()["primary_video"]
    assert detail["technical"]["primary_video"] == primary

    refused = submit(path, 2, **{**fields, "parent_file_ids": "first"})
    assert refused.status_code == 422 and "must list record numbers" in refused.text


def test_filenames_form(submit: Submit, api: Api) -> None:
    file_id = api.mutate("POST", "/files", filenames=["a.mkv"])["file_id"]
    leads_to(
        submit(f"/files/{file_id}/filenames", 1, filenames="b.mkv\r\n\r\nc.mkv"),
        f"/files/{file_id}",
    )
    assert api.file(file_id)["filenames"] == ["a.mkv", "b.mkv", "c.mkv"]


def test_assigning_needs_a_video(submit: Submit, api: Api) -> None:
    file_id = api.mutate("POST", "/files", filenames=["a.mkv"])["file_id"]
    missing = submit(f"/files/{file_id}/assign", 1)
    assert missing.status_code == 422 and "video_id: is required" in missing.text
    unknown = submit(f"/files/{file_id}/assign", 1, video_id="something")
    assert unknown.status_code == 422 and "choose a record" in unknown.text
    no_old = submit(f"/files/{file_id}/assign-replace", 1, video_id="1")
    assert no_old.status_code == 422 and "old_file_id: is required" in no_old.text


def test_bulk_and_keep_forms(submit: Submit, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    one, two = (api.mutate("POST", "/files", filenames=[n])["file_id"] for n in ("a", "b"))
    rows = [f"{one}:1", f"{two}:1"]
    leads_to(
        submit(
            "/files/bulk", bulk_action="assign", file=rows, video_id=str(video), back="/files?q=a"
        ),
        "/files?q=a",
    )
    assert api.file(one)["video_id"] == api.file(two)["video_id"] == video
    rows = [f"{one}:2", f"{two}:2"]
    made = submit("/files/bulk", bulk_action="assign_new", file=rows, name="New")
    leads_to(made, f"/videos/{video + 1}")

    path = f"/videos/{video + 1}/keep"
    several = submit(path, keep=[f"{one}:3", f"{two}:3"], reject=[f"{two}:3"])
    assert several.status_code == 422 and "keep: choose one file to keep" in several.text
    leads_to(submit(path, keep=f"{one}:3", reject=[f"{one}:3", f"{two}:3"]), f"/videos/{video + 1}")
    assert (api.file(one)["assessment"], api.file(two)["assessment"]) == ("kept", "rejected")

    refusals: list[tuple[dict[str, Any], str]] = [
        ({"bulk_action": "assess"}, "file: select at least one file"),
        ({"bulk_action": "assess", "file": "first"}, "file: is not a listed file"),
        ({"bulk_action": "assign", "file": f"{one}:4"}, "video_id: choose the video to assign"),
        ({"bulk_action": "burn", "file": f"{one}:4"}, "bulk_action: unknown action"),
    ]
    for fields, message in refusals:
        refused = submit("/files/bulk", **fields)
        assert refused.status_code == 422 and message in refused.text


def test_merge_form_takes_chosen_values(submit: Submit, api: Api) -> None:
    survivor = api.mutate(
        "POST",
        "/files",
        filenames=["a.mkv"],
        fingerprint=fingerprint(HASH_B),
        technical=technical(duration=10),
    )["file_id"]
    provisional = api.mutate(
        "POST", "/files", filenames=["b.mkv"], technical=technical(duration=20)
    )
    form = {
        "action": "merge_provisional",
        "file_id": str(provisional["file_id"]),
        "survivor_file_id": str(survivor),
        "confirmed": "1",
        "back": "/files?q=b",
    }
    asked = submit("/actions/preview", **form)
    assert asked.status_code == 200 and 'name="preview_token"' not in asked.text
    key = "/technical/duration_us"
    assert f'value="{key}"' in asked.text
    chosen = {"conflict_key": key, f"choice:{key}": "value"}
    refused = submit("/actions/preview", **form, **chosen, **{f"value:{key}": "{"})
    assert refused.status_code == 422 and "enter the value as JSON" in refused.text
    ready = submit("/actions/preview", **form, **chosen, **{f"value:{key}": json.dumps(15)})
    token = re.search(r'name="preview_token" value="([^"]+)"', ready.text)
    assert token
    leads_to(
        submit("/actions/commit", preview_token=token.group(1), back="/files?q=b"), "/files?q=b"
    )
    assert api.file(survivor)["technical"]["duration_us"] == 15
    assert api.file(survivor)["filenames"] == ["a.mkv", "b.mkv"]

    unknown = submit("/actions/preview", action="burn", file_id="1")
    assert unknown.status_code == 422 and "action: unknown action" in unknown.text


def test_unknown_picker(submit: Submit, client: TestClient) -> None:
    del submit  # Signs in.
    assert client.get("/pick/planets?field=x&x=mars").status_code == 404
