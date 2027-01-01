"""Videos marked as not wanted (docs/DESIGN.md "Videos not wanted"): setting the mark, what it
leaves out, and where it shows."""

import html
import re
import uuid
from typing import Any

from fastapi.testclient import TestClient

from server_helpers import Api, error_code, start_queue
from test_collection_actions import action, commit
from test_web import overview_tile, sign_in

TAG = ">not wanted</span>"


def _video(api: Api, name: str, *, not_wanted: bool = False, **extra: Any) -> int:
    video_id: int = api.mutate("POST", "/videos", name=name, **extra)["video_id"]
    if not_wanted:
        api.mutate("PATCH", f"/videos/{video_id}", expected_revision=1, not_wanted=True)
    return video_id


def _file(api: Api, name: str, **extra: Any) -> int:
    file_id: int = api.mutate("POST", "/files", filenames=[name], **extra)["file_id"]
    return file_id


def _listed(client: TestClient, url: str) -> list[int]:
    body = client.get(url).text.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    return [int(m) for m in re.findall(r'<td><a href="/videos/(\d+)">v', body)]


def test_the_mark_is_an_ordinary_edit(api: Api) -> None:
    video = _video(api, "V", notes="seen it")
    file = _file(api, "v.mkv", video_id=video, assessment="kept")
    assert api.video(video)["not_wanted"] is False

    path = f"/videos/{video}"
    assert api.mutate("PATCH", path, expected_revision=1, not_wanted=True)["revision"] == 2
    # Setting it again changes nothing, and an edit that leaves it out keeps it.
    assert api.mutate("PATCH", path, expected_revision=2, not_wanted=True)["revision"] == 2
    assert api.mutate("PATCH", path, expected_revision=2, name="W")["revision"] == 3
    marked = api.video(video)
    assert (marked["name"], marked["notes"], marked["not_wanted"]) == ("W", "seen it", True)
    assert api.file(file)["assessment"] == "kept"  # Its files are assessed on their own.

    assert api.mutate("PATCH", path, expected_revision=3, not_wanted=False)["revision"] == 4
    assert api.video(video)["not_wanted"] is False


def test_the_mark_cannot_be_null(api: Api) -> None:
    video = _video(api, "V")
    body = {"operation_id": str(uuid.uuid4()), "expected_revision": 1, "not_wanted": None}
    response = api.client.patch(f"/api/v1/videos/{video}", json=body, headers=api.headers)
    assert response.status_code == 422
    assert error_code(response) == "validation_error"


def test_deleting_a_marked_video(api: Api) -> None:
    video = _video(api, "V", not_wanted=True)
    assert api.mutate("DELETE", f"/videos/{video}", expected_revision=2)["deleted"] is True
    assert api.get(f"/videos/{video}").status_code == 404


def test_api_lists_by_the_mark(api: Api) -> None:
    wanted = _video(api, "Wanted")
    unwanted = _video(api, "Unwanted", not_wanted=True)

    def ids(**params: str) -> list[int]:
        return [v["id"] for v in api.get("/videos", **params).json()["items"]]

    assert ids() == [wanted, unwanted]
    assert ids(not_wanted="true") == [unwanted]
    assert ids(not_wanted="false") == [wanted]
    assert api.get("/videos", not_wanted="maybe").status_code == 422


def test_overview_leaves_out_videos_not_wanted(client: TestClient, api: Api) -> None:
    kinds: dict[str, dict[str, Any]] = {
        "No accepted file": {},
        "Clips without a known source": {"clip_classification": "clip"},
    }
    expected: dict[str, int] = {}
    for label, extra in kinds.items():
        expected[label] = _video(api, label, **extra)
        unwanted = _video(api, f"{label}, not wanted", not_wanted=True, **extra)
        if label == "No accepted file":
            for video in (expected[label], unwanted):
                _file(api, f"{video}.mkv", video_id=video, assessment="rejected")
    sign_in(client)

    page = client.get("/").text
    for label, video in expected.items():
        href, count = overview_tile(page, label)
        assert (label, count, _listed(client, href)) == (label, 1, [video])


def test_video_list_filters_and_tags(client: TestClient, api: Api) -> None:
    wanted = _video(api, "Wanted")
    unwanted = _video(api, "Unwanted", not_wanted=True)
    sign_in(client)
    assert _listed(client, "/videos") == [wanted, unwanted]
    assert _listed(client, "/videos?wanted=yes") == [wanted]
    assert _listed(client, "/videos?wanted=bogus") == [wanted, unwanted]
    assert _listed(client, "/videos?wanted=no") == [unwanted]

    page = client.get("/videos?wanted=no").text
    assert TAG in page
    assert '<option value="no" selected>No</option>' in page
    assert "More filters (1 set)" in page
    assert 'href="/videos?wanted=no&amp;sort=name"' in page  # Sorting keeps the filter.
    assert TAG not in client.get("/videos?wanted=yes").text


def test_compare_queue_keeps_the_filter_and_the_mark_does_not_end_it(
    client: TestClient, api: Api
) -> None:
    videos = [_video(api, "Wanted"), _video(api, "Unwanted", not_wanted=True)]
    for video in videos:
        for n in range(2):
            _file(api, f"{video}-{n}.mkv", video_id=video)
    csrf = sign_in(client)

    # Unreviewed files still need a decision, so a video not wanted is not stepped over.
    assert _listed(client, "/videos?files=to_compare") == videos
    opened = start_queue(client, "/videos?files=to_compare&wanted=yes")
    page = client.get(opened).text
    assert "1 of 1 · 1 left" in page
    assert 'href="/videos?wanted=yes&amp;files=to_compare">Back to list' in page

    # Marking from a queue stays in it.
    back = re.search(r'name="back" value="([^"]+)">\s*<button[^>]*>Mark as not wanted', page)
    assert back and html.unescape(back.group(1)) == opened
    response = client.post(
        f"/videos/{videos[0]}/wanted",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": "1",
            "not_wanted": "1",
            "back": opened,
        },
        follow_redirects=False,
    )
    assert (response.status_code, response.headers["location"]) == (303, opened)


def test_video_page_marks_and_unmarks(client: TestClient, api: Api) -> None:
    video = _video(api, "V", notes="seen it")
    _file(api, "a.mkv", video_id=video, assessment="rejected")
    _file(api, "b.mkv", video_id=video)
    csrf = sign_in(client)

    def post(value: str, revision: int) -> Any:
        data = {
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(revision),
            "not_wanted": value,
        }
        return client.post(f"/videos/{video}/wanted", data=data, follow_redirects=False)

    page = client.get(f"/videos/{video}").text
    assert "Mark as not wanted</button>" in page
    assert TAG not in page and "No copy of this video is wanted." not in page

    response = post("1", 1)
    assert (response.status_code, response.headers["location"]) == (303, f"/videos/{video}")
    page = client.get(f"/videos/{video}").text
    assert TAG in page and "No copy of this video is wanted." in page
    assert re.search(
        rf'<a href="/files\?video={video}"[^>]*>1 of its files</a> is not rejected\.', page
    )
    assert "Wanted again</button>" in page
    assert post("0", 1).status_code == 409  # The page was loaded before the mark.

    # The edit form does not touch the mark.
    edit = {"csrf_token": csrf, "operation_id": str(uuid.uuid4()), "expected_revision": "2"}
    edit |= {"name": "W", "notes": "seen it", "clip_classification": "unknown"}
    client.post(f"/videos/{video}/edit", data=edit)
    assert (api.video(video)["name"], api.video(video)["not_wanted"]) == ("W", True)

    assert post("0", 3).status_code == 303
    assert api.video(video)["not_wanted"] is False


def test_the_mark_shows_where_a_video_is_chosen(client: TestClient, api: Api) -> None:
    video = _video(api, "Harbor Lights", not_wanted=True)
    assigned = _file(api, "Harbor Lights.mkv", video_id=video, assessment="rejected")
    found_again = _file(api, "Harbor Lights 1080p.mkv")
    sign_in(client)

    page = client.get(f"/files/{found_again}").text
    assert re.search(
        rf'<a href="/videos/{video}">Harbor Lights</a> <span class="tag"[^>]*{TAG}', page
    )
    assert TAG in client.get(f"/files/{assigned}").text
    for path in (
        "/pick/videos?field=video_id&video_id=harbor",
        "/search/suggestions?q=harbor+lights",
    ):
        assert "1 file · not wanted" in client.get(path).text, path


def test_merging_keeps_the_mark_of_either_video(client: TestClient, api: Api) -> None:
    sign_in(client)
    for survivor_marked, duplicate_marked in ((False, True), (True, False), (False, False)):
        survivor = _video(api, "A", not_wanted=survivor_marked)
        duplicate = _video(api, "A (2024)", not_wanted=duplicate_marked)
        plan = action(
            api,
            "merge_video",
            duplicate_video_id=duplicate,
            survivor_video_id=survivor,
            same_video_confirmed=True,
        )
        expected = survivor_marked or duplicate_marked
        assert plan["status"] == "ready"
        assert plan["proposal"]["before"]["duplicate"]["not_wanted"] is duplicate_marked
        assert plan["proposal"]["result"]["not_wanted"] is expected
        commit(api, plan["preview_token"])
        assert api.video(survivor)["not_wanted"] is expected
