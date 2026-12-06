"""The browser pages: signing in, forms, queues, and previewed actions."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import KEY, item
from videx.server.app import Settings
from videx.server.context import Videx

HD = {"video_codec": "h264", "width": 1920, "height": 1080, "duration_us": 600_000_000}
SD = {"video_codec": "h264", "width": 1280, "height": 720, "duration_us": 600_500_000}


@pytest.fixture
def two(api: TestClient) -> None:
    """Two copies of one film, not yet identified."""
    items = [item(1, "Big Buck Bunny 1080p.mkv", **HD), item(2, "big.buck.bunny.mp4", **SD)]
    assert api.post("/api/collect", json={"items": items}).status_code == 200


def _digest(page: str) -> str:
    found = re.search(r'name="digest" value="([0-9a-f]{16})"', page)
    assert found is not None, page
    return found[1]


def test_signing_in(app: Videx) -> None:
    browser = TestClient(app, follow_redirects=False)
    assert browser.get("/files?view=kept").headers["location"] == (
        "/sign-in?next=%2Ffiles%3Fview%3Dkept"
    )
    assert browser.post("/sign-in", data={"api_key": "wrong"}).status_code == 401
    signed = browser.post("/sign-in?next=//evil.example", data={"api_key": KEY})
    assert signed.headers["location"] == "/"  # Never redirected off the site.
    assert "httponly" in signed.headers["set-cookie"].lower()
    assert browser.get("/").status_code == 200
    browser.cookies.clear()
    browser.cookies.set("videx", "1." + "0" * 64)  # Expired and forged.
    assert browser.get("/").status_code == 303


def test_forms_from_other_sites_are_refused(web: TestClient) -> None:
    other = {"sec-fetch-site": "cross-site"}
    assert web.post("/videos", data={"name": "x"}, headers=other).status_code == 403
    assert (
        web.post(
            "/videos", data={"name": "x"}, headers={"origin": "https://evil.example"}
        ).status_code
        == 403
    )
    assert (
        web.post("/videos", data={"name": "x"}, headers={"origin": "http://testserver"}).status_code
        == 303
    )


@pytest.mark.usefixtures("two")
def test_every_page_renders(web: TestClient) -> None:
    web.post("/videos", data={"name": "Big Buck Bunny", "clip": "not_clip"})
    web.post("/files/1/assign", data={"video": "v1", "back": "/"})
    pages = [
        "/",
        "/videos",
        "/videos?files=to_compare&sort=-name",
        "/videos/1",
        "/files",
        "/files?view=unidentified&q=bunny",
        "/files?view=rejected",
        "/files/1",
        "/files/2",
        "/sign-in",
    ]
    for page in pages:
        assert web.get(page).status_code == 200, page
    assert "v1 Big Buck Bunny" in web.get("/files/2").text  # Suggested by name and duration.


@pytest.mark.usefixtures("two")
def test_the_unidentified_queue_moves_on(web: TestClient) -> None:
    web.post("/videos", data={"name": "Big Buck Bunny"})
    back = "/files/1?queue=1&at=0"
    decided = web.post("/files/1/decide", data={"video": "1", "assessment": "kept", "back": back})
    assert decided.headers["location"] == back
    assert web.get(back).headers["location"] == "/files/2?queue=1&done=1"


@pytest.mark.usefixtures("two")
def test_actions_apply_only_the_plan_that_was_shown(web: TestClient) -> None:
    web.post("/videos", data={"name": "Big Buck Bunny"})
    for n in (1, 2):
        web.post(f"/files/{n}/assign", data={"video": "v1", "back": "/"})
    form = {"subject": "1", "other": "2", "back": "/videos/1"}
    shown = web.post("/actions/replace", data=form)
    assert "#1: unreviewed → rejected (replaced)" in shown.text
    web.post("/files/2/assessment", data={"assessment": "needs_upgrade", "back": "/"})
    stale = web.post("/actions/replace", data={**form, "digest": _digest(shown.text)})
    assert stale.status_code == 200  # Shown again, not applied.
    applied = web.post("/actions/replace", data={**form, "digest": _digest(stale.text)})
    assert applied.headers["location"] == "/videos/1"
    assert "rejected" in web.get("/files/1").text


@pytest.mark.usefixtures("two")
def test_refusals_and_mistakes_are_explained(web: TestClient) -> None:
    web.post("/videos", data={"name": "Film"})
    cycle = web.post("/videos/1/components", data={"lines": "v1 itself"})
    assert cycle.status_code == 409
    assert "part or source of itself" in cycle.text
    assert (
        web.post("/files/9/assessment", data={"assessment": "kept", "back": "/"}).status_code == 404
    )
    edit = {"video": "v1", "width": "1280", "height": ""}
    assert web.post("/files/2/edit", data=edit).status_code in (409, 422)
    assert web.post("/files/2/assign", data={"video": "twelve", "back": "/"}).status_code == 409
    bulk = {"file": ["1", "2"], "op": "assess", "assessment": "needs_upgrade", "back": "/files"}
    assert web.post("/files/bulk", data=bulk).status_code == 303
    assert "needs upgrade" in web.get("/files?view=needs_upgrade").text.replace("_", " ")


def test_settings_from_the_environment(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text(KEY + "\n")
    settings = Settings.from_env({"VIDEX_API_KEY_FILE": str(key_file), "VIDEX_PORT": "9000"})
    assert (settings.api_key, settings.port) == (KEY, 9000)
    with pytest.raises(ValueError, match="api_key"):
        Settings.from_env({"VIDEX_API_KEY": "short"})


@pytest.mark.usefixtures("two")
def test_editing_records(web: TestClient) -> None:
    bulk = {"file": ["1", "2"], "op": "assign_new", "name": "Big Buck Bunny", "back": "/files"}
    assert web.post("/files/bulk", data=bulk).status_code == 303
    edit = {
        "video": "v1",
        "derivation": "reencode",
        "parents": "#1",
        "width": "1280",
        "height": "720",
        "bitrate_bps": "2000000",
        "notes": " soft ",
    }
    assert web.post("/files/2/edit", data=edit).status_code == 303
    web.post(
        "/files/1/edit",
        data={"video": "v1", "width": "1920", "height": "1080", "bitrate_bps": "8000000"},
    )
    web.post("/files/2/names", data={"names": "first.mkv\n\nsecond.mkv"})
    web.post("/files/2/origins", data={"add": "example.org"})
    web.post("/files/2/origins", data={"add": "", "remove": "example.org"})
    page = web.get("/files/2").text
    assert "second.mkv" in page
    assert "soft" in page
    assert "example.org" not in page

    queue = web.get("/videos/1?queue=1")
    assert queue.status_code == 200
    assert 'id="compare"' in queue.text
    assert web.get("/videos?files=to_compare&sort=gap").status_code == 200
    assert web.post("/files/1/delete").status_code == 409  # #2 was derived from it.

    web.post("/videos", data={"name": "Trailer"})
    video = {"name": "Trailer", "clip": "clip", "source": "v1", "notes": "teaser"}
    assert web.post("/videos/2/edit", data=video).status_code == 303
    assert web.post("/videos/1/delete").status_code == 409
    assert web.post("/videos/2/components", data={"lines": "v1 opening"}).status_code == 303
    web.post("/files/2/unassign", data={"back": "/files/2"})
    web.post("/files/2/delete")
    assert web.get("/files/2").status_code == 404
