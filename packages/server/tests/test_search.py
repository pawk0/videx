"""The search box (docs/DESIGN.md "Catalog views"): suggestions, and the page of finds."""

import html
import re
import uuid

import pytest
from fastapi.testclient import TestClient

from server_helpers import HASH_A, HASH_B, Api, fingerprint
from test_web import sign_in

LINK = "https://harbor.example/releases/1?ref=a&b=c"


def _video(api: Api, name: str, **extra: object) -> int:
    video_id: int = api.mutate("POST", "/videos", name=name, **extra)["video_id"]
    return video_id


def _file(api: Api, *names: str, **extra: object) -> int:
    file_id: int = api.mutate("POST", "/files", filenames=list(names), **extra)["file_id"]
    return file_id


def _found(page: str) -> list[str]:
    """The records found, as the paths they link to."""
    return re.findall(r'<li><a href="([^"]+)"', page)


def _suggested(client: TestClient, text: str) -> list[str]:
    response = client.get("/search/suggestions", params={"q": text})
    assert response.status_code == 200, response.text
    return _found(response.text)


def test_search_finds_every_kind_of_record(client: TestClient, api: Api) -> None:
    video = _video(api, "Harbor", clip_classification="clip")
    _video(api, "Lighthouse")
    file = _file(
        api,
        "Harbor.mkv",
        video_id=video,
        assessment="needs_upgrade",
        origins=[{"kind": "url", "value": LINK, "label": "Mirror"}],
    )
    sign_in(client)

    page = html.unescape(client.get("/search", params={"q": " HARBOR "}).text)
    origin = _found(page)[-1]
    assert _found(page) == [f"/videos/{video}", f"/files/{file}", origin]
    assert re.fullmatch(r"/origins/\d+", origin)
    assert [*re.findall(r"<h2>(.*?)</h2>", page)] == ["Videos", "Files", "Origins"]
    assert "1 file · clip" in page
    assert f"needs upgrade · v{video} Harbor · provisional" in page
    assert "Mirror · 1 file" in page
    assert 'type="search" name="q" value="HARBOR"' in page  # Kept in the box, to refine.
    assert _suggested(client, "harbor") == _found(page)

    # By a label, and by a pasted link, whose special characters are taken as they are.
    assert _suggested(client, "mirror") == [origin]
    assert _suggested(client, LINK) == [origin]
    assert _suggested(client, "har%bor") == []


def test_search_shows_an_origins_warning(client: TestClient, api: Api) -> None:
    _file(api, "a.mkv", origins=[{"kind": "website", "value": "Harbor"}])
    csrf = sign_in(client)
    [origin] = _suggested(client, "harbor")
    form = {"csrf_token": csrf, "operation_id": str(uuid.uuid4()), "warning": "Watermarked"}
    assert client.post(f"{origin}/warning", data=form).status_code == 200
    assert "⚠ Watermarked" in client.get("/search/suggestions", params={"q": "harbor"}).text
    assert _suggested(client, "watermark") == [origin]


def test_search_by_number(client: TestClient, api: Api) -> None:
    first, second = _video(api, "First"), _video(api, "Second")
    a, b = _file(api, "a.mkv"), _file(api, "b.mkv")
    assert (first, second) == (a, b)  # Videos and files are numbered apart.
    sign_in(client)
    assert _suggested(client, str(second)) == [f"/videos/{second}", f"/files/{b}"]
    assert _suggested(client, f"V{second}") == [f"/videos/{second}"]
    assert _suggested(client, f"#{b}") == [f"/files/{b}"]
    assert _suggested(client, "#99") == []
    # Only the whole text is a number: this is a name that starts with one.
    assert _suggested(client, f"{second} years") == []
    assert _suggested(client, "9" * 30) == []


def test_search_by_hash_and_identity_tag(client: TestClient, api: Api) -> None:
    a = _file(api, "a.mkv", fingerprint=fingerprint(HASH_A))
    _file(api, "b.mkv", fingerprint=fingerprint(HASH_B))
    sign_in(client)
    assert _suggested(client, HASH_A) == [f"/files/{a}"]
    assert _suggested(client, HASH_A[:6].upper()) == [f"/files/{a}"]
    assert _suggested(client, HASH_A[:5]) == []
    assert _suggested(client, f"Never seen [vx-v7-{HASH_A[:8]}].mkv") == [f"/files/{a}"]


def test_search_names_the_filename_that_matches(client: TestClient, api: Api) -> None:
    _file(api, "Another.mkv", "Zebra.mkv")
    sign_in(client)
    page = client.get("/search/suggestions", params={"q": "zebra"}).text
    assert "Zebra.mkv" in page
    assert "Another.mkv" not in page


def test_submitting_opens_the_only_find(client: TestClient, api: Api) -> None:
    video = _video(api, "Harbor")
    sign_in(client)
    response = client.get("/search", params={"q": "harbor"}, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, f"/videos/{video}")
    # Found by its number and by its name, it is still only one.
    named = _video(api, "v2")
    assert named == 2
    response = client.get("/search", params={"q": "v2"}, follow_redirects=False)
    assert response.headers["location"] == "/videos/2"

    _file(api, "harbor.mkv")
    assert client.get("/search", params={"q": "harbor"}, follow_redirects=False).status_code == 200


def test_longer_groups_link_to_their_list(client: TestClient, api: Api) -> None:
    videos = [_video(api, f"Harbor & {n}") for n in range(1, 8)]
    files = [_file(api, f"harbor & {n}.mkv") for n in range(1, 6)]
    sign_in(client)
    page = client.get("/search/suggestions", params={"q": "harbor &"}).text
    # Videos by name and files newest first, as in the lists the links open.
    assert _found(page) == [
        *(f"/videos/{v}" for v in videos[:5]),
        *(f"/files/{f}" for f in reversed(files)),
    ]
    links = re.findall(r'<a class="more" href="([^"]+)">(.*?)</a>', page)
    assert [text for _, text in links] == ["All 7 matching videos →"]
    listed = client.get(html.unescape(links[0][0])).text
    assert re.findall(r'class="main"><a href="(/videos/\d+)"', listed) == [
        f"/videos/{v}" for v in videos
    ]
    # The page has room for them all.
    assert "matching videos" not in client.get("/search", params={"q": "harbor &"}).text


def test_a_record_found_by_number_does_not_hide_a_match(client: TestClient, api: Api) -> None:
    _video(api, "First")
    for n in range(5):
        _video(api, f"Part 1.{n}")
    sign_in(client)
    page = client.get("/search/suggestions", params={"q": "1"}).text
    assert _found(page)[0] == "/videos/1"
    assert len(_found(page)) == 5
    assert "All 5 matching videos →" in page  # One gave its place to video 1.


def test_search_without_text_or_finds(client: TestClient) -> None:
    sign_in(client)
    assert client.get("/search/suggestions", params={"q": "  "}).text == ""
    assert "No matches." in client.get("/search/suggestions", params={"q": "zzz"}).text
    assert "Enter part of a video name" in client.get("/search").text
    assert "No video, file, or origin matches." in client.get("/search?q=zzz").text


@pytest.mark.parametrize("path", ["/search?q=x", "/search/suggestions?q=x"])
def test_search_requires_sign_in(client: TestClient, path: str) -> None:
    response = client.get(path, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/sign-in")
    assert "site-search" not in client.get("/sign-in").text
