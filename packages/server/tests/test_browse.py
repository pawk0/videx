"""Browser catalog: overview counts, sortable numbered list pages, and the vendored htmx."""

import re

from fastapi.testclient import TestClient

from server_helpers import Api, fingerprint, technical
from test_web import sign_in

DASH = chr(0x2013)  # The pager separates item ranges with an en dash.


def _file(api: Api, index: int, **extra: object) -> int:
    file_id: int = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(f"{index:064x}", size=1000 * index),
        technical=technical(width=640 * index, height=360 * index),
        filenames=[f"file-{index:02d}.mkv"],
        **extra,
    )["file_id"]
    return file_id


def _file_ids(html: str) -> list[int]:
    body = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    return [int(m) for m in re.findall(r'<td><a href="/files/(\d+)(?:\?[^"]*)?">#', body)]


def test_htmx_is_served_locally(client: TestClient) -> None:
    sign_in(client)
    page = client.get("/videos").text
    assert "unpkg.com" not in page
    assert "/static/htmx.min.js" in page
    script = client.get("/static/htmx.min.js")
    assert script.status_code == 200
    assert 'version:"2.0.4"' in script.text


def test_overview_counts_items_needing_attention(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    api.mutate("POST", "/videos", name="Clip", clip_classification="clip")
    _file(api, 1, video_id=video, assessment="kept")
    _file(api, 2, assessment="needs_upgrade")
    api.mutate("POST", "/files", filenames=["only-a-name.mkv"])  # Provisional, unidentified.
    sign_in(client)

    response = client.get("/", follow_redirects=False)
    assert response.status_code == 200
    html = response.text

    def tile(label: str) -> int:
        match = re.search(rf'<span class="count">(\d+)</span>\s*<span class="label">{label}', html)
        assert match, label
        return int(match.group(1))

    assert tile("Unidentified files") == 2
    assert tile("Unreviewed files") == 1
    assert tile("Provisional files") == 1
    assert tile("Needs upgrade") == 1
    assert tile("Clips without source") == 1
    assert "2 videos · 3 files" in html
    assert "only-a-name.mkv" in html and "file-02.mkv" in html
    assert "file-01.mkv" not in html  # Assigned files are not listed as needing attention.


def test_files_page_sorts_and_numbers_pages(client: TestClient, api: Api) -> None:
    ids = [_file(api, i) for i in range(1, 8)]
    sign_in(client)

    first = client.get("/files?per_page=25").text
    assert _file_ids(first) == ids
    assert f"1{DASH}7 of 7 files" in first

    by_size = client.get("/files?sort=size&dir=desc").text
    assert _file_ids(by_size) == list(reversed(ids))
    # The active header links to the opposite direction and keeps the filters.
    assert 'href="/files?sort=size"' in by_size

    resolution = client.get("/files?sort=resolution").text
    assert _file_ids(resolution) == ids


def test_list_pages_have_previous_and_next_links(client: TestClient, api: Api) -> None:
    for i in range(30):
        api.mutate("POST", "/videos", name=f"Video {i:02d}")
    sign_in(client)

    page_two = client.get("/videos?per_page=25&page=2&sort=name&dir=desc").text
    assert f"26{DASH}30 of 30 videos" in page_two
    assert "Page 2 of 2" in page_two
    assert 'href="/videos?sort=name&amp;dir=desc&amp;per_page=25"' in page_two  # Previous.
    assert 'rel="next"' not in page_two
    assert "Video 04" in page_two and "Video 05" not in page_two

    page_one = client.get("/videos?per_page=25&sort=name&dir=desc").text
    assert 'href="/videos?sort=name&amp;dir=desc&amp;per_page=25&amp;page=2" rel="next"' in page_one

    # A page past the end, or nonsense parameters, still render the nearest valid page.
    assert "Page 2 of 2" in client.get("/videos?per_page=25&page=99").text
    assert client.get("/videos?page=x&sort=bogus&per_page=7").status_code == 200


def test_file_view_filters_combine_with_sorting(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    assigned = _file(api, 1, video_id=video)
    loose = [_file(api, i) for i in (2, 3)]
    sign_in(client)

    html = client.get("/files?view=unidentified&sort=id&dir=desc").text
    assert _file_ids(html) == list(reversed(loose))
    assert assigned not in _file_ids(html)
    assert '<a class="sort active" href="/files?view=unidentified">File ▼' in html
