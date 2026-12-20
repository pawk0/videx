"""Warnings set on origins in the browser catalog (docs/DESIGN.md "Origin warnings")."""

import html
import re
import uuid
from typing import Any

from fastapi.testclient import TestClient

from server_helpers import Api, fingerprint, technical
from test_web import sign_in

SITE = {"kind": "website", "value": "BadRips"}
WARNING = "Burned-in watermark in the top corner"


def add(api: Api, n: int, *origins: dict[str, Any], **extra: Any) -> int:
    file_id: int = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(f"{n:064x}", 1000 * n),
        technical=technical(),
        filenames=[f"f{n}.mkv"],
        origins=list(origins),
        **extra,
    )["file_id"]
    return file_id


def origin_of(api: Api, file_id: int) -> int:
    origin_id: int = api.file(file_id)["origins"][0]["origin_id"]
    return origin_id


def set_warning(
    client: TestClient, csrf: str, origin_id: int, warning: str, expected: str = ""
) -> Any:
    return client.post(
        f"/origins/{origin_id}/warning",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "warning": warning,
            "expected": expected,
        },
        follow_redirects=False,
    )


def test_set_change_and_clear_a_warning(client: TestClient, api: Api) -> None:
    file_id = add(api, 1, SITE)
    origin_id = origin_of(api, file_id)
    csrf = sign_in(client)
    page = client.get(f"/origins/{origin_id}").text
    assert "Warn about this origin" in page

    response = set_warning(client, csrf, origin_id, f"  {WARNING}\n")
    assert response.status_code == 303
    assert response.headers["location"] == f"/origins/{origin_id}"
    page = html.unescape(client.get(f"/origins/{origin_id}").text)
    assert f"⚠ {WARNING}" in page
    assert f'name="expected" value="{WARNING}"' in page

    assert set_warning(client, csrf, origin_id, "Poor encodes", WARNING).status_code == 303
    assert "⚠ Poor encodes" in client.get(f"/origins/{origin_id}").text

    # Blank clears it.
    assert set_warning(client, csrf, origin_id, "  ", "Poor encodes").status_code == 303
    page = client.get(f"/origins/{origin_id}").text
    assert "Poor encodes" not in page and "Warn about this origin" in page


def test_a_warning_changed_meanwhile_is_not_overwritten(client: TestClient, api: Api) -> None:
    origin_id = origin_of(api, add(api, 1, SITE))
    csrf = sign_in(client)
    assert set_warning(client, csrf, origin_id, WARNING).status_code == 303
    # A second page that loaded before the warning was set.
    stale = set_warning(client, csrf, origin_id, "Something else", "")
    assert stale.status_code == 409
    assert "changed after it was loaded" in stale.text
    assert WARNING in client.get(f"/origins/{origin_id}").text


def test_a_retried_warning_edit_is_applied_once(client: TestClient, api: Api) -> None:
    origin_id = origin_of(api, add(api, 1, SITE))
    csrf = sign_in(client)
    data = {
        "csrf_token": csrf,
        "operation_id": str(uuid.uuid4()),
        "warning": WARNING,
        "expected": "",
    }
    for _ in range(2):  # The retry replays the receipt instead of failing on ``expected``.
        response = client.post(f"/origins/{origin_id}/warning", data=data, follow_redirects=False)
        assert response.status_code == 303, response.text


def test_unknown_origin(client: TestClient) -> None:
    csrf = sign_in(client)
    assert set_warning(client, csrf, 999, WARNING).status_code == 404


def test_origins_list_shows_and_filters_warnings(client: TestClient, api: Api) -> None:
    warned = origin_of(api, add(api, 1, SITE))
    add(api, 2, {"kind": "website", "value": "GoodRips"})
    csrf = sign_in(client)
    set_warning(client, csrf, warned, WARNING)

    listing = html.unescape(client.get("/origins").text)
    assert f"⚠ {WARNING}" in listing and "GoodRips" in listing
    only = client.get("/origins", params={"warned": "1"}).text
    assert "BadRips" in only and "GoodRips" not in only
    searched = client.get("/origins", params={"q": "watermark"}).text
    assert "BadRips" in searched and "GoodRips" not in searched


def test_file_page_shows_its_origins_warnings(client: TestClient, api: Api) -> None:
    url = {"kind": "url", "value": "https://example.com/r/1", "label": "Release 1"}
    file_id = add(api, 1, SITE, url)
    other = add(api, 2, {"kind": "website", "value": "GoodRips"})
    ids = {o["kind"]: o["origin_id"] for o in api.file(file_id)["origins"]}
    site_id, url_id = ids["website"], ids["url"]
    csrf = sign_in(client)
    set_warning(client, csrf, site_id, WARNING)
    set_warning(client, csrf, url_id, "Audio out of sync")

    page = html.unescape(client.get(f"/files/{file_id}").text)
    # Above the identification panel, so it is seen while reviewing the file.
    banner = page.split('<div class="origin-warnings">', 1)[1].split('id="identify"', 1)[0]
    assert f'<a href="/origins/{site_id}" class="wrap">BadRips</a>: {WARNING}' in banner
    # A link is named by this file's label for it.
    assert f'<a href="/origins/{url_id}" class="wrap">Release 1</a>: Audio out of sync' in banner
    assert "origin-warnings" not in client.get(f"/files/{other}").text


def test_video_page_and_compare_panel_show_origin_warnings(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="Warned")["video_id"]
    kept = add(api, 1, {"kind": "website", "value": "GoodRips"}, video_id=video, assessment="kept")
    flagged = add(api, 2, SITE, video_id=video)
    csrf = sign_in(client)

    def compare_row() -> str | None:
        panel = client.get(f"/videos/{video}").text.split('id="compare"', 1)[1]
        rows = re.findall(r"<th>Origin warnings</th>(.*?)</tr>", panel, re.DOTALL)
        return rows[0] if rows else None

    assert compare_row() is None  # No warned origin among the compared files: no row.
    set_warning(client, csrf, origin_of(api, flagged), WARNING)

    row = compare_row()
    assert row is not None
    cells = re.findall(r'<td class="wrap">(.*?)</td>', row, re.DOTALL)
    assert len(cells) == 2
    kept_cell, flagged_cell = cells  # Accepted first, then unreviewed.
    assert kept_cell == "—"
    assert WARNING in flagged_cell
    files_table = client.get(f"/videos/{video}").text.split('id="compare"', 1)[0]
    assert WARNING in files_table
    assert f'href="/files/{kept}"' in files_table
