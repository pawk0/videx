"""Browser catalog: overview counts, sortable numbered list pages, and the vendored htmx."""

import itertools
import re

from fastapi.testclient import TestClient

from server_helpers import Api, fingerprint, technical
from test_web import overview_tile, sign_in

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
    return [int(m) for m in re.findall(r'<td><a href="/files/(\d+)"[^>]*>#', body)]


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
        return overview_tile(html, label)[1]

    assert tile("Unidentified files") == 2
    assert tile("Unreviewed files") == 1
    assert tile("Provisional files") == 1
    assert tile("Needs upgrade") == 1
    assert tile("Clips without a known source") == 1
    assert "2 videos · 3 files" in html
    assert "only-a-name.mkv" in html and "file-02.mkv" in html
    assert "file-01.mkv" not in html  # Assigned files are not listed as needing attention.


def test_overview_counts_videos_without_an_accepted_file(client: TestClient, api: Api) -> None:
    def video(name: str, *assessments: str) -> int:
        video_id: int = api.mutate("POST", "/videos", name=name)["video_id"]
        for assessment in assessments:
            _file(api, next(numbers), video_id=video_id, assessment=assessment)
        return video_id

    numbers = itertools.count(1)
    video("Without files")
    video("Kept", "kept", "rejected")
    video("Upgrade", "needs_upgrade")
    undecided = video("Undecided", "unreviewed")
    refused = video("Refused", "rejected", "superseded")
    sign_in(client)

    href, count = overview_tile(client.get("/").text, "No accepted file")
    assert count == 2
    listed = client.get(href).text.split("<tbody>", 1)[1]
    assert set(re.findall(r'class="main"><a href="/videos/(\d+)"', listed)) == {
        str(undecided),
        str(refused),
    }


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

    by_name = client.get("/files?sort=filename&dir=desc").text
    assert _file_ids(by_name) == list(reversed(ids))
    assert 'href="/files?sort=codec">Codec</a>' in by_name
    assert _file_ids(client.get("/files?sort=codec").text) == ids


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

    html = client.get("/files?video=unidentified&sort=id&dir=desc").text
    assert _file_ids(html) == list(reversed(loose))
    assert assigned not in _file_ids(html)
    assert '<a class="sort active" href="/files?video=unidentified">File ▼' in html


def test_file_filters_combine(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="Harbor")["video_id"]
    waiting = _file(api, 1)
    junk = _file(api, 2, assessment="rejected")
    provisional = api.mutate("POST", "/files", filenames=["only-a-name.mkv"])["file_id"]
    kept = _file(api, 3, video_id=video, assessment="kept")
    upgrade = _file(api, 4, video_id=video, assessment="needs_upgrade")
    sign_in(client)

    def listed(query: str) -> list[int]:
        return _file_ids(client.get(f"/files?{query}").text)

    unidentified = client.get("/files?video=unidentified").text
    assert _file_ids(unidentified) == [waiting, provisional]
    assert "<h1>Unidentified</h1>" in unidentified
    assert '<select name="assessment" aria-label="Assessment">' in unidentified
    assert "1 rejected file without a video is left out" in unidentified
    assert 'href="/files?video=unidentified&amp;assessment=rejected">Show them' in unidentified
    # Asking for rejected files lists the ones rejected without being identified.
    rejected = client.get("/files?video=unidentified&assessment=rejected").text
    assert _file_ids(rejected) == [junk]
    assert "<h1>Unidentified · Rejected</h1>" in rejected
    assert "Review one by one" not in rejected and "left out" not in rejected

    assert listed("video=unidentified&fingerprint=provisional") == [provisional]
    assert listed("video=unidentified&assessment=unreviewed&fingerprint=complete") == [waiting]
    assert listed("video=assigned") == [kept, upgrade]
    assert listed("fingerprint=complete") == [waiting, junk, kept, upgrade]
    upgrades = client.get("/files?assessment=needs_upgrade").text
    assert _file_ids(upgrades) == [upgrade]
    assert "<h1>Needs upgrade</h1>" in upgrades and "<th>Known sources</th>" in upgrades
    # One video's files, filtered further; the video stays a choice in the Video filter.
    of_video = client.get(f"/files?video={video}&assessment=kept").text
    assert _file_ids(of_video) == [kept]
    assert f'Kept files of <a href="/videos/{video}">v{video} Harbor</a>' in of_video
    assert f'<option value="{video}" selected>v{video} Harbor</option>' in of_video
    # Unknown values are ignored rather than refused.
    everything = [waiting, junk, provisional, kept, upgrade]
    assert listed("video=x&assessment=nope&fingerprint=bogus") == everything
    assert "<h1>All files</h1>" in client.get("/files").text


def test_video_clip_filter(client: TestClient, api: Api) -> None:
    def video(name: str, **extra: object) -> int:
        video_id: int = api.mutate("POST", "/videos", name=name, **extra)["video_id"]
        return video_id

    source = video("Source", clip_classification="not_clip")
    sourced = video("Sourced clip", clip_classification="clip", source_video_id=source)
    loose = video("Loose clip", clip_classification="clip")
    unknown = video("Unknown")
    sign_in(client)

    def listed(query: str) -> list[int]:
        body = client.get(f"/videos?{query}").text.split("<tbody>", 1)[1]
        return [int(m) for m in re.findall(r'<tr>\s*<td><a href="/videos/(\d+)">v', body)]

    assert listed("clip=clip") == [sourced, loose]
    assert listed("clip=without_source") == [loose]
    assert listed("clip=not_clip") == [source]
    assert listed("clip=unknown") == [unknown]
    assert listed("clip=bogus") == [source, sourced, loose, unknown]

    page = client.get("/videos?clip=without_source").text
    assert "<h1>Clips without a known source</h1>" in page
    assert '<option value="without_source" selected>Yes, without a known source</option>' in page
    assert '<option value="not_clip">No</option>' in page
    assert 'name="source_missing"' not in page  # One dropdown, no separate checkbox.
    assert 'Clip: <select name="clip">' in page and 'Files: <select name="files">' in page
    assert ">Has files, none accepted</option>" in page
    assert ">Has files to compare</option>" in page


def test_lists_clear_filters_and_show_readable_values(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="Full", clip_classification="not_clip")["video_id"]
    _file(api, 1, video_id=video, assessment="needs_upgrade")
    sign_in(client)

    videos = client.get("/videos?clip=not_clip&files=any&sort=name").text
    assert '<a href="/videos?sort=name">Clear filters</a>' in videos
    assert '<td data-label="Clip">Not a clip</td>' in videos
    assert "More filters (2 set)" in videos  # On narrow screens the filters are folded away.
    assert ">More filters</label>" in client.get("/videos?q=anything").text
    assert "Clear filters" not in client.get("/videos?sort=name").text

    files = client.get(f"/files?video={video}&issue=none&dir=desc&per_page=25").text
    assert '<a href="/files?dir=desc&amp;per_page=25">Clear filters</a>' in files
    assert "<td>needs upgrade</td>" in files
    assert "Clear filters" not in client.get("/files?dir=desc").text
