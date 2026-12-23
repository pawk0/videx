"""Browser catalog tools: record pickers, video list counts, bulk file changes, origins pages."""

import re
import uuid
from typing import Any

from fastapi.testclient import TestClient

from server_helpers import HASH_A, HASH_B, Api, fingerprint
from test_web import sign_in


def _video(api: Api, name: str, **extra: Any) -> int:
    video_id: int = api.mutate("POST", "/videos", name=name, **extra)["video_id"]
    return video_id


def _file(api: Api, name: str, **extra: Any) -> int:
    file_id: int = api.mutate("POST", "/files", filenames=[name], **extra)["file_id"]
    return file_id


def _post(client: TestClient, csrf: str, path: str, **data: Any) -> Any:
    body = {"csrf_token": csrf, "operation_id": str(uuid.uuid4()), **data}
    return client.post(path, data=body, follow_redirects=False)


def _picks(client: TestClient, kind: str, text: str, **extra: str) -> list[str]:
    response = client.get(f"/pick/{kind}", params={"field": "f", "f": text, **extra})
    assert response.status_code == 200, response.text
    return re.findall(r'data-value="([^"]*)"', response.text)


# ---------------------------------------------------------------- pickers


def test_video_picker_matches_number_and_name(client: TestClient, api: Api) -> None:
    first = _video(api, "Mountain Trip")
    second = _video(api, "City Walk")
    sign_in(client)
    assert _picks(client, "videos", "trip") == [f"v{first} Mountain Trip"]
    assert _picks(client, "videos", f"v{second}") == [f"v{second} City Walk"]
    assert _picks(client, "videos", "") == []
    assert "No matches" in client.get("/pick/videos", params={"field": "f", "f": "zzz"}).text


def test_file_picker_matches_filename_hash_and_tag(client: TestClient, api: Api) -> None:
    video = _video(api, "V")
    a = _file(api, "holiday.mkv", fingerprint=fingerprint(HASH_A), video_id=video)
    b = _file(api, "other.mkv", fingerprint=fingerprint(HASH_B))
    sign_in(client)
    assert _picks(client, "files", "holiday") == [f"#{a} holiday.mkv"]
    assert _picks(client, "files", HASH_B[:10]) == [f"#{b} other.mkv"]
    assert _picks(client, "files", f"x [vx-v{video}-{HASH_A[:8]}].mkv") == [f"#{a} holiday.mkv"]
    assert _picks(client, "files", f"#{b}") == [f"#{b} other.mkv"]
    # A field listing several files searches only the entry being typed and inserts numbers.
    assert _picks(client, "files", f"#{a}, oth", multiple="1") == [f"#{b}"]


def test_pickers_require_sign_in(client: TestClient) -> None:
    response = client.get("/pick/videos", params={"field": "f", "f": "x"}, follow_redirects=False)
    assert response.status_code == 303


def test_picker_values_are_accepted_by_forms(client: TestClient, api: Api) -> None:
    video = _video(api, "Target")
    source = _file(api, "source.mkv", fingerprint=fingerprint(HASH_A))
    child = _file(api, "child.mkv", fingerprint=fingerprint(HASH_B))
    csrf = sign_in(client)

    assigned = _post(
        client, csrf, f"/files/{child}/assign", expected_revision="1", video_id=f"v{video} Target"
    )
    assert assigned.status_code == 303, assigned.text
    edited = _post(
        client,
        csrf,
        f"/files/{child}/edit",
        expected_revision=str(api.file(child)["revision"]),
        video_id=f"v{video} Target",
        derivation_type="reencode",
        parent_file_ids=f"#{source}, ",
    )
    assert edited.status_code == 303, edited.text
    detail = api.file(child)
    assert detail["video_id"] == video
    assert detail["parent_file_ids"] == [source]

    garbage = _post(
        client, csrf, f"/files/{source}/assign", expected_revision="1", video_id="Target"
    )
    assert garbage.status_code == 422
    assert "choose a record" in garbage.text


def test_pages_render_picker_fields(client: TestClient, api: Api) -> None:
    video = _video(api, "Named")
    file_id = _file(api, "f.mkv", video_id=video)
    sign_in(client)
    page = client.get(f"/files/{file_id}").text
    assert 'hx-get="/pick/videos"' in page
    assert f'value="v{video} Named"' in page
    assert 'hx-get="/pick/files"' in page
    # Asset URLs carry a content hash so browsers never keep a stale stylesheet or script.
    assert re.search(r'href="/static/style\.css\?v=[0-9a-f]{12}"', page)
    assert re.search(r'src="/static/catalog\.js\?v=[0-9a-f]{12}"', page)
    assert client.get("/static/catalog.js").status_code == 200


def test_pages_have_a_favicon_before_sign_in(client: TestClient) -> None:
    link = re.search(
        r'<link rel="icon" href="(/static/favicon\.ico\?v=\w+)"', client.get("/sign-in").text
    )
    assert link is not None
    icon = client.get(link[1])
    assert icon.status_code == 200
    assert icon.content.startswith(b"\0\0\1\0")  # The .ico file signature.


# ---------------------------------------------------------------- video list


def test_video_list_counts_and_filters_files(client: TestClient, api: Api) -> None:
    empty = _video(api, "Empty")
    kept = _video(api, "Kept")
    rejected = _video(api, "Rejected only")
    _file(api, "k1.mkv", video_id=kept, assessment="kept")
    _file(api, "k2.mkv", video_id=kept, assessment="needs_upgrade")
    _file(api, "r.mkv", video_id=rejected, assessment="rejected")
    sign_in(client)

    def ids(query: str) -> list[int]:
        html = client.get(f"/videos?{query}").text
        body = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        return [int(m) for m in re.findall(r'<td><a href="/videos/(\d+)">v', body)]

    assert ids("files=none") == [empty]
    assert ids("files=any") == [kept, rejected]
    assert ids("files=no_accepted") == [rejected]
    assert ids("files=needs_upgrade") == [kept]
    assert ids("sort=files&dir=desc") == [kept, rejected, empty]
    html = client.get("/videos").text
    assert f'<a href="/files?video={kept}">2</a>' in html
    assert "1 needs upgrade" in html
    filtered = client.get(f"/files?video={kept}").text
    assert "k1.mkv" in filtered
    assert "r.mkv" not in filtered


# ---------------------------------------------------------------- bulk


def _bulk(client: TestClient, csrf: str, api: Api, ids: list[int], **data: Any) -> Any:
    rows = [f"{i}:{api.file(i)['revision']}" for i in ids]
    return _post(client, csrf, "/files/bulk", file=rows, back="/files?video=unidentified", **data)


def test_bulk_assign_and_assess(client: TestClient, api: Api) -> None:
    video = _video(api, "Target")
    files = [_file(api, f"{n}.mkv") for n in ("a", "b", "c")]
    csrf = sign_in(client)
    page = client.get("/files?video=unidentified").text
    assert 'action="/files/bulk"' in page
    assert f'name="file" value="{files[0]}:1"' in page

    assigned = _bulk(client, csrf, api, files[:2], bulk_action="assign", video_id=f"v{video}")
    assert assigned.status_code == 303, assigned.text
    assert assigned.headers["location"] == "/files?video=unidentified"
    assert [api.file(f)["video_id"] for f in files] == [video, video, None]

    assessed = _bulk(client, csrf, api, files, bulk_action="assess", assessment="rejected")
    assert assessed.status_code == 303, assessed.text
    assert {api.file(f)["assessment"] for f in files} == {"rejected"}


def test_bulk_assign_to_new_video(client: TestClient, api: Api) -> None:
    files = [_file(api, f"part{n}.mkv") for n in (1, 2)]
    csrf = sign_in(client)
    response = _bulk(client, csrf, api, files, bulk_action="assign_new", name="Parts")
    assert response.status_code == 303, response.text
    video = int(response.headers["location"].rsplit("/", 1)[1])
    assert api.video(video)["name"] == "Parts"
    assert [api.file(f)["video_id"] for f in files] == [video, video]


def test_bulk_change_is_all_or_nothing(client: TestClient, api: Api) -> None:
    files = [_file(api, f"{n}.mkv") for n in ("a", "b")]
    csrf = sign_in(client)
    stale = [f"{files[0]}:1", f"{files[1]}:1"]
    api.mutate("POST", f"/files/{files[1]}/assessment", expected_revision=1, assessment="kept")
    response = _post(
        client, csrf, "/files/bulk", file=stale, bulk_action="assess", assessment="rejected"
    )
    assert response.status_code == 409
    assert [api.file(f)["assessment"] for f in files] == ["unreviewed", "kept"]

    nothing = _post(client, csrf, "/files/bulk", bulk_action="assess", assessment="kept")
    assert nothing.status_code == 422


# ---------------------------------------------------------------- origins


def test_origins_list_filters_and_detail(client: TestClient, api: Api) -> None:
    magnet = "magnet:?xt=urn:btih:abc"
    rejected = _file(
        api,
        "release.mkv",
        assessment="rejected",
        flaws="blurry",
        origins=[{"kind": "magnet", "value": magnet, "label": "Group A"}],
    )
    _file(api, "site.mkv", origins=[{"kind": "website", "value": "Example Site"}])
    sign_in(client)

    page = client.get("/origins").text
    assert magnet in page
    assert "Example Site" in page
    assert "1 rejected" in page

    found = client.get("/origins", params={"q": "Group"}).text
    assert magnet in found
    assert "Example Site" not in found
    by_status = client.get("/origins", params={"assessment": "rejected"}).text
    assert "Example Site" not in by_status
    by_kind = client.get("/origins", params={"kind": "website"}).text
    assert magnet not in by_kind

    origin_id = api.file(rejected)["origins"][0]["origin_id"]
    detail = client.get(f"/origins/{origin_id}")
    assert detail.status_code == 200
    assert f'href="/files/{rejected}"' in detail.text
    assert "blurry" in detail.text
    assert "Group A" in detail.text
    assert f'href="/origins/{origin_id}"' in client.get(f"/files/{rejected}").text
    assert client.get("/origins/999").status_code == 404


def test_origins_sort_by_first_label(client: TestClient, api: Api) -> None:
    for n, labels in enumerate((["beta", "Aardvark"], [None], [None, "Alpha"])):
        for m, label in enumerate(labels):
            origin = {"kind": "website", "value": f"Site {n}"}
            _file(api, f"{n}-{m}.mkv", origins=[origin | ({"label": label} if label else {})])
    sign_in(client)

    def order(query: str) -> list[str]:
        return re.findall(r">Site (\d)</a>", client.get(f"/origins?{query}").text)

    assert order("sort=labels") == ["2", "0", "1"]
    assert order("sort=labels&dir=desc") == ["0", "2", "1"]


def test_origin_files_are_sortable(client: TestClient, api: Api) -> None:
    video = _video(api, "V")

    def add(name: str, assessment: str, **details: object) -> int:
        origin = {"kind": "website", "value": "Site", **details}
        return _file(api, name, assessment=assessment, origins=[origin])

    a = add("b.mkv", "unreviewed", label="beta", notes="Zoomed")
    b = add("C.mkv", "rejected", label="Alpha")
    c = _file(
        api,
        "a.mkv",
        video_id=video,
        assessment="kept",
        origins=[{"kind": "website", "value": "Site", "notes": "cropped"}],
    )
    origin = api.file(b)["origins"][0]["origin_id"]
    api.mutate("POST", f"/files/{b}/origins/{origin}/filenames", expected_revision=1, add=["C.mkv"])
    sign_in(client)

    def order(query: str = "") -> list[int]:
        page = client.get(f"/origins/{origin}{query}").text
        return [int(i) for i in re.findall(r'<td><a href="/files/(\d+)">#', page)]

    assert order() == [c, b, a]  # Latest first.
    assert order("?sort=bogus") == [c, b, a]
    assert order("?sort=added") == [a, b, c]
    assert order("?sort=file") == [a, b, c]
    assert order("?sort=file&dir=desc") == [c, b, a]
    assert order("?sort=filename") == [c, a, b]
    assert order("?sort=assessment") == [c, b, a]
    # Blank values come last in either direction.
    assert order("?sort=video") == [c, a, b]
    assert order("?sort=label") == [b, a, c]
    assert order("?sort=label&dir=desc") == [a, b, c]
    assert order("?sort=notes") == [c, a, b]
    assert order("?sort=names") == [b, a, c]

    page = client.get(f"/origins/{origin}").text
    assert f'aria-sort="descending"><a class="sort active" href="/origins/{origin}?sort=added"' in (
        page
    )
    assert f'href="/origins/{origin}?sort=file"' in page
    page = client.get(f"/origins/{origin}?sort=file").text
    assert f'href="/origins/{origin}?sort=file&amp;dir=desc"' in page
    assert f'href="/origins/{origin}?sort=added&amp;dir=desc"' in page
