import hashlib
import html
import itertools
import re
import uuid
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server_helpers import (
    API_KEY,
    HASH_A,
    HASH_B,
    Api,
    Clock,
    fingerprint,
    make_settings,
    start_queue,
    technical,
)
from videx_server.app import build_services, create_app
from videx_server.db.models import FileAddition
from videx_server.services.context import Services
from videx_server.web.requests import local_path, see_other


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, html
    return match.group(1)


def sign_in(client: TestClient, key: str = API_KEY) -> str:
    page = client.get("/sign-in")
    assert page.status_code == 200
    response = client.post(
        "/sign-in",
        data={"api_key": key, "csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return csrf_from(client.get("/videos").text)


def overview_tile(page: str, label: str) -> tuple[str, int]:
    """Where the overview's tile leads, and its count."""
    match = re.search(
        r'<a class="tile[^"]*" href="([^"]+)">\s*<span class="count">(\d+)</span>'
        rf'\s*<span class="label">{label}</span>',
        page,
    )
    assert match, label
    return html.unescape(match.group(1)), int(match.group(2))


def test_pages_require_sign_in(client: TestClient) -> None:
    response = client.get("/videos", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in"


def test_sign_in_requires_csrf_and_valid_key(client: TestClient) -> None:
    client.get("/sign-in")
    no_csrf = client.post("/sign-in", data={"api_key": API_KEY, "csrf_token": "x"})
    assert no_csrf.status_code == 403
    page = client.get("/sign-in")
    wrong = client.post("/sign-in", data={"api_key": "y" * 40, "csrf_token": csrf_from(page.text)})
    assert wrong.status_code == 401
    assert "y" * 40 not in wrong.text


def test_pages_show_the_server_version_once_signed_in(client: TestClient) -> None:
    footer = f"Videx server {version('videx-server')}"
    assert footer not in client.get("/sign-in").text
    sign_in(client)
    assert footer in client.get("/").text
    assert footer in client.get("/files").text


def test_session_cookie_holds_random_token(client: TestClient) -> None:
    sign_in(client)
    token = client.cookies.get("videx_session")
    assert token and API_KEY not in token


def test_mutations_require_csrf(client: TestClient) -> None:
    csrf = sign_in(client)
    blocked = client.post("/videos", data={"name": "X", "operation_id": str(uuid.uuid4())})
    assert blocked.status_code == 403
    created = client.post(
        "/videos",
        data={"name": "X", "operation_id": str(uuid.uuid4()), "csrf_token": csrf},
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert "X" in client.get(created.headers["location"]).text


def test_sessions_expire_without_renewal(client: TestClient, clock: Clock) -> None:
    sign_in(client)
    clock.advance(days=6, hours=23)
    assert client.get("/videos", follow_redirects=False).status_code == 200
    clock.advance(hours=1)
    assert client.get("/videos", follow_redirects=False).status_code == 303


def test_sign_out_revokes_immediately(client: TestClient) -> None:
    csrf = sign_in(client)
    token = client.cookies.get("videx_session")
    response = client.post("/sign-out", data={"csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 303
    client.cookies.set("videx_session", token or "")
    assert client.get("/videos", follow_redirects=False).status_code == 303


def test_api_key_change_invalidates_sessions(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "catalog.sqlite3"
    first = build_services(make_settings(path))
    first.clock = clock
    client = TestClient(create_app(first))
    sign_in(client)
    token = client.cookies.get("videx_session")
    first.database.dispose()

    rotated = build_services(make_settings(path, api_key="r" * 40))
    rotated.clock = clock
    restarted = TestClient(create_app(rotated))
    restarted.cookies.set("videx_session", token or "")
    assert restarted.get("/videos", follow_redirects=False).status_code == 303
    rotated.database.dispose()


def test_session_cookie_cannot_call_json_api(client: TestClient) -> None:
    sign_in(client)
    assert client.get("/api/v1/server-info").status_code == 401


def test_catalog_pages_render(client: TestClient, api: Api, services: Services) -> None:
    del services
    video = api.mutate("POST", "/videos", name="Clip <b>", clip_classification="clip")["video_id"]
    file_id = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(),
        technical=technical(),
        filenames=["a.mkv"],
        video_id=video,
        flaws="watermark",
        assessment="needs_upgrade",
    )["file_id"]
    sign_in(client)
    for path in (
        "/videos",
        "/videos?clip=without_source",
        f"/videos/{video}",
        "/files",
        "/files?assessment=needs_upgrade",
        "/files?video=unidentified",
        f"/files/{file_id}",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
    assert "Clip &lt;b&gt;" in client.get(f"/videos/{video}").text
    assert "watermark" in client.get("/files?assessment=needs_upgrade").text


def test_values_are_worded_the_same_on_every_page(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V", clip_classification="not_clip")["video_id"]
    add = {"filenames": ["a.mkv"], "assessment": "needs_upgrade"}
    assigned = api.mutate("POST", "/files", video_id=video, **add)["file_id"]
    api.mutate("POST", "/files", **add)  # Unidentified, so the overview lists it.
    sign_in(client)
    for path in ("/", "/files", f"/files/{assigned}", f"/videos/{video}"):
        page = client.get(path).text
        assert "needs upgrade" in page, path
        assert not re.search(r">\s*needs_upgrade\s*<", page), path
    for path in ("/videos", f"/videos/{video}"):
        page = client.get(path).text
        assert "Not a clip" in page, path
        assert not re.search(r">\s*not_clip\s*<", page), path


def test_action_preview_and_confirm(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    source = api.mutate("POST", "/files", filenames=["s"], video_id=video)["file_id"]
    encode = api.mutate(
        "POST",
        "/files",
        filenames=["e"],
        video_id=video,
        derivation_type="reencode",
        parent_file_ids=[source],
    )["file_id"]
    csrf = sign_in(client)
    preview = client.post(
        "/actions/preview",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "action": "keep_encode_supersede_source",
            "file_id": str(encode),
            "back": f"/files/{encode}",
        },
    )
    assert preview.status_code == 200
    token = re.search(r'name="preview_token" value="([^"]+)"', preview.text)
    assert token
    confirmed = client.post(
        "/actions/commit",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "preview_token": token.group(1),
            "back": f"/files/{encode}",
        },
        follow_redirects=False,
    )
    assert confirmed.status_code == 303
    assert api.file(source)["assessment"] == "superseded"
    assert api.file(encode)["assessment"] == "kept"


def test_fingerprint_is_completed_from_the_file_page(client: TestClient, api: Api) -> None:
    file_id = api.mutate("POST", "/files", filenames=["a.mkv"])["file_id"]
    csrf = sign_in(client)
    form = {
        "csrf_token": csrf,
        "operation_id": str(uuid.uuid4()),
        "action": "complete_fingerprint",
        "file_id": str(file_id),
        "full_hash": "ab" * 32,
        "byte_size": "1000",
        "back": f"/files/{file_id}",
    }
    # Without the confirmation there is nothing to preview.
    assert client.post("/actions/preview", data=form).status_code == 422
    preview = client.post("/actions/preview", data={**form, "confirmed": "1"})
    assert preview.status_code == 200
    token = re.search(r'name="preview_token" value="([^"]+)"', preview.text)
    assert token
    confirmed = client.post(
        "/actions/commit",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "preview_token": token.group(1),
            "back": f"/files/{file_id}",
        },
        follow_redirects=False,
    )
    assert confirmed.headers["location"] == f"/files/{file_id}"
    assert api.file(file_id)["fingerprint"] == fingerprint("ab" * 32, 1000)


def test_web_errors_render_html(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    api.mutate("POST", "/files", filenames=["x"], video_id=video)
    csrf = sign_in(client)
    response = client.post(
        f"/videos/{video}/delete",
        data={"csrf_token": csrf, "operation_id": str(uuid.uuid4()), "expected_revision": "1"},
    )
    assert response.status_code == 409
    assert "text/html" in response.headers["content-type"]
    assert "delete_blocked" in response.text


def test_origin_forms_edit_correct_and_link_names(client: TestClient, api: Api) -> None:
    file_id = api.mutate(
        "POST",
        "/files",
        filenames=["a.mkv", "b.mkv"],
        origins=[{"kind": "website", "value": "Site", "label": "old"}],
    )["file_id"]
    origin_id = api.file(file_id)["origins"][0]["origin_id"]
    csrf = sign_in(client)
    page = client.get(f"/files/{file_id}").text
    assert f"/files/{file_id}/origins/{origin_id}/correct" in page
    assert f"/files/{file_id}/origins/{origin_id}/filenames" in page

    def post(path: str, **data: object) -> None:
        revision = api.file(file_id)["revision"]
        body = {"csrf_token": csrf, "operation_id": str(uuid.uuid4())}
        body["expected_revision"] = str(revision)
        response = client.post(path, data={**body, **data}, follow_redirects=False)
        assert response.status_code == 303, response.text

    base = f"/files/{file_id}/origins/{origin_id}"
    post(f"{base}/edit", label="new label", notes="some notes")
    origin = api.file(file_id)["origins"][0]
    assert (origin["label"], origin["notes"]) == ("new label", "some notes")

    post(f"{base}/filenames", filenames=["a.mkv", "b.mkv"])
    assert api.file(file_id)["origins"][0]["filenames"] == ["a.mkv", "b.mkv"]
    post(f"{base}/filenames", linked=["a.mkv", "b.mkv"], filenames=["b.mkv"])
    assert api.file(file_id)["origins"][0]["filenames"] == ["b.mkv"]

    post(f"{base}/correct", kind="url", value="https://example.com/r", label="fixed", notes="")
    [corrected] = api.file(file_id)["origins"]
    assert corrected["kind"] == "url" and corrected["value"] == "https://example.com/r"
    assert corrected["label"] == "fixed" and corrected["notes"] is None
    assert corrected["filenames"] == ["b.mkv"]


def test_unidentified_file_is_watched_beside_files_a_match_keeps(
    client: TestClient, api: Api
) -> None:
    def add(video: int, n: int, assessment: str) -> int:
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            filenames=[f"Harbor Lights {n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    video = api.mutate("POST", "/videos", name="Harbor Lights")["video_id"]
    kept, fresh = add(video, 1, "kept"), add(video, 2, "unreviewed")
    add(video, 3, "rejected")
    add(video, 4, "superseded")
    loose = api.mutate("POST", "/files", filenames=["harbor lights.mp4"])["file_id"]
    sign_in(client)

    def watched() -> list[int]:
        page = client.get(f"/files/{loose}").text
        return [int(n) for n in re.findall(rf"compare\?left=(\d+)&amp;right={loose}\"", page)]

    # Accepted files only, while the video has any.
    assert watched() == [kept]

    # Then its unreviewed files; rejected and superseded ones are often deleted, so never.
    api.mutate(
        "POST",
        f"/files/{kept}/assessment",
        expected_revision=api.file(kept)["revision"],
        assessment="rejected",
    )
    assert watched() == [fresh]
    api.mutate(
        "POST",
        f"/files/{fresh}/assessment",
        expected_revision=api.file(fresh)["revision"],
        assessment="superseded",
    )
    assert watched() == []


def test_unidentified_file_shows_matches_and_assigns(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="Sunset Over Lake")["video_id"]
    existing = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(),
        technical=technical(),
        filenames=["Sunset Over Lake [1080p].mkv"],
        video_id=video,
    )["file_id"]
    loose = api.mutate(
        "POST",
        "/files",
        filenames=["sunset over lake [720p].mp4"],
        technical=technical(codec="h264", width=1280, height=720),  # Same duration.
    )["file_id"]
    csrf = sign_in(client)

    page = client.get(f"/files/{loose}").text
    assert "Identify this file" in page
    assert "<td>similar to the video title, similar to a known filename, same duration</td>" in page
    assert f'<a href="/videos/{video}">v{video}</a>' in page  # Number in its own column.
    assert 'value="Sunset Over Lake"' in page  # Suggested new-video name, tidied.
    # Links to the collector carry only catalog file numbers: play this file, or watch it
    # (right) beside the suggested video's file (left).
    assert f'href="videx-collector://play?file={loose}"' in page
    assert f'href="videx-collector://compare?left={existing}&amp;right={loose}"' in page

    def post(path: str, **data: str) -> None:
        body = {
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(loose)["revision"]),
        }
        response = client.post(path, data={**body, **data}, follow_redirects=False)
        assert response.status_code == 303, response.text

    post(f"/files/{loose}/assign", video_id=str(video))
    assert api.file(loose)["video_id"] == video
    assert "Identify this file" not in client.get(f"/files/{loose}").text

    assert f'action="/videos/{video}/files/{loose}/unassign"' in client.get(f"/videos/{video}").text
    post(f"/videos/{video}/files/{loose}/unassign")
    assert api.file(loose)["video_id"] is None
    assert f"/files/{loose}/unassign" not in client.get(f"/videos/{video}").text
    post(f"/files/{loose}/assign", video_id=str(video))

    other = api.mutate("POST", "/files", filenames=["Brand new clip.mkv"])["file_id"]
    body = {
        "csrf_token": csrf,
        "operation_id": str(uuid.uuid4()),
        "expected_revision": str(api.file(other)["revision"]),
        "name": "Brand new clip",
    }
    response = client.post(f"/files/{other}/assign-new", data=body, follow_redirects=False)
    assert response.status_code == 303, response.text
    new_video = api.file(other)["video_id"]
    assert new_video is not None and api.video(new_video)["name"] == "Brand new clip"
    # Resending the same operation replays it instead of creating a second video.
    again = client.post(f"/files/{other}/assign-new", data=body, follow_redirects=False)
    assert again.status_code == 303
    assert api.file(other)["video_id"] == new_video


def test_new_video_name_is_tidied_from_the_filename(client: TestClient, api: Api) -> None:
    messy, clean = (
        api.mutate("POST", "/files", filenames=[name])["file_id"]
        for name in ("file.name.something [1080p].mkv", "Fine Name.mkv")
    )
    sign_in(client)
    page = client.get(f"/files/{messy}").text
    assert 'name="name" value="File Name Something"' in page
    assert 'data-swap-name="file.name.something"' in page
    page = client.get(f"/files/{clean}").text
    assert 'name="name" value="Fine Name"' in page
    assert "data-swap-name" not in page  # Nothing was changed, so nothing to switch to.


def test_unidentified_queue_moves_on_after_assigning(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="Target")["video_id"]
    a, b, c, d = (
        api.mutate("POST", "/files", filenames=[f"clip {x}.mkv"])["file_id"] for x in "abcd"
    )
    api.mutate("POST", "/files", filenames=["other.mkv"])  # Filtered out by the search below.
    csrf = sign_in(client)

    listing = client.get("/files?video=unidentified&q=clip").text
    assert "Review one by one" in listing
    # A click on a file's number starts the queue at that file (catalog.js).
    assert f'<a href="/files/{b}" data-start-queue="{b}" hx-boost="false">' in listing
    assert "data-start-queue" not in client.get("/files").text
    assert "Review one by one" not in client.get("/files").text

    assert start_queue(client, "/files?video=unidentified&q=clip") == f"/files/{a}?queue=1"
    opened = start_queue(client, "/files?video=unidentified&q=clip", b)
    assert opened == f"/files/{b}?queue=2"
    page = client.get(opened).text
    assert "Unidentified · 2 of 4 · 4 left" in page
    assert 'href="/files?video=unidentified&amp;q=clip">Back to list' in page
    assert f'<span class="muted">File #{b}</span> clip b.mkv</h1>' in page
    assert 'class="inline new-video"' in page
    assert f'href="/files/{a}?queue=2">' in page  # Prev
    assert f'href="/files/{c}?queue=2">Skip' in page
    plain = client.get(f"/files/{b}").text  # Without the queue's number: no bar.
    assert 'class="queue' not in plain

    def post(path: str, file_id: int, **data: str) -> str:
        body = {
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(file_id)["revision"]),
        }
        response = client.post(path, data={**body, **data}, follow_redirects=False)
        assert response.status_code == 303, response.text
        return response.headers["location"]

    queue = {"queue": "2"}
    after = post(f"/files/{b}/assign", b, video_id=str(video), **queue)
    assert after == f"/files/{c}?queue=2&done={b}"
    page = client.get(after).text
    assert "Unidentified · 3 of 4 · 3 left" in page  # On to c; b is done.
    assert f"#{b}</a> assigned to" in page
    assert f'value="/files/{b}?queue=2"' in page  # Undo returns to b.

    undone = post(f"/videos/{video}/files/{b}/unassign", b, back=f"/files/{b}?queue=2")
    assert undone == f"/files/{b}?queue=2"
    assert api.file(b)["video_id"] is None
    # An off-site back address falls back to the video page.
    post(f"/files/{b}/assign", b, video_id=str(video))
    assert post(f"/videos/{video}/files/{b}/unassign", b, back="//example.com") == (
        f"/videos/{video}"
    )

    # The queue follows the list's sort order.
    descending = client.get(
        start_queue(client, "/files?video=unidentified&q=clip&dir=desc", c)
    ).text
    assert f'href="/files/{b}?queue=3">Skip' in descending

    # Creating a video moves on too; the last file stays put and says so.
    after = post(f"/files/{c}/assign-new", c, name="New one", **queue)
    assert after == f"/files/{d}?queue=2&done={c}"
    last = post(f"/files/{d}/assign", d, video_id=str(video), **queue)
    assert last == f"/files/{d}?queue=2&done={d}"
    page = client.get(last).text
    assert "End of the list" in page and "Unidentified · 4 of 4 · 2 left" in page  # a and b.
    # Without the queue, assigning stays on the file as before.
    assert post(f"/files/{a}/assign", a, video_id=str(video)) == f"/files/{a}"


def test_rejected_files_do_not_wait_to_be_identified(client: TestClient, api: Api) -> None:
    a, junk, b = (
        api.mutate("POST", "/files", filenames=[f"{x}.mkv"])["file_id"]
        for x in ("first", "junk", "second")
    )
    api.mutate("POST", f"/files/{junk}/assessment", expected_revision=1, assessment="rejected")
    csrf = sign_in(client)

    home = client.get("/").text
    assert re.search(r'<span class="count">2</span>\s*<span class="label">Unidentified', home)
    assert "first.mkv" in home and "second.mkv" in home and "junk.mkv" not in home
    listing = client.get("/files?video=unidentified").text
    assert f'href="/files/{junk}' not in listing
    assert "1 rejected file without a video is left out" in listing
    assert "rejected file" not in client.get("/files").text  # Only the unidentified list says so.
    page = client.get(start_queue(client, "/files?video=unidentified")).text
    assert "Unidentified · 1 of 2 · 2 left" in page
    assert f'href="/files/{b}?queue=1">Skip' in page  # Past the rejected file.

    # Rejecting a file from the queue keeps the queue; the file drops out of it.
    response = client.post(
        f"/files/{b}/assessment",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(b)["revision"]),
            "assessment": "rejected",
            "back": f"/files/{b}?queue=1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    page = client.get(response.headers["location"]).text
    assert "Unidentified · 2 of 2 · 1 left" in page
    assert f'href="/files/{a}?queue=1">' in page  # Prev
    assert f'value="/files/{b}?queue=1"' in page  # The form keeps the queue.


def test_unidentified_queue_keeps_every_filter(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="Target")["video_id"]

    def unidentified(n: int, **extra: Any) -> int:
        file_id: int = api.mutate("POST", "/files", filenames=[f"{n}.mkv"], **extra)["file_id"]
        return file_id

    first = unidentified(1, fingerprint=fingerprint(f"{1:064x}"))
    unidentified(2, fingerprint=fingerprint(f"{2:064x}"), assessment="kept")
    provisional = unidentified(3)  # No fingerprint: a provisional record, unreviewed too.
    last = unidentified(4, fingerprint=fingerprint(f"{4:064x}"))
    csrf = sign_in(client)

    listing = "/files?video=unidentified&assessment=unreviewed"
    opened = start_queue(client, listing)
    assert opened == f"/files/{first}?queue=1"
    page = client.get(opened).text
    assert "Unidentified · 1 of 3 · 3 left" in page  # Not the kept one.
    assert f'href="/files/{provisional}?queue=1">Skip' in page
    assert 'href="/files?video=unidentified&amp;assessment=unreviewed">Back to list' in page
    page = client.get(start_queue(client, listing + "&fingerprint=complete")).text
    assert "Unidentified · 1 of 2 · 2 left" in page  # Nor the provisional one.

    # The queue's filter and the assessment that "Assign & keep" posts do not mix.
    response = client.post(
        f"/files/{first}/assign-decide",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(first)["revision"]),
            "video_id": str(video),
            "assessment": "kept",
            "queue": "2",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert api.file(first)["assessment"] == "kept"
    assert response.headers["location"] == f"/files/{last}?queue=2&done={first}"


def _reviewable_video(api: Api, name: str, *assessments: str) -> tuple[int, list[int]]:
    """A video with one file per assessment, and their numbers."""
    video = api.mutate("POST", "/videos", name=name)["video_id"]
    ids = [
        api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(hashlib.sha256(f"{name} {n}".encode()).hexdigest(), 1000 + n),
            filenames=[f"{name} {n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]
        for n, assessment in enumerate(assessments)
    ]
    return video, ids


def test_identifying_keeps_and_rejects_beside_unreviewed_files(
    client: TestClient, api: Api
) -> None:
    video, (first, second) = _reviewable_video(api, "Quiet Harbor", "unreviewed", "unreviewed")
    loose, later = (
        api.mutate("POST", "/files", filenames=[f"quiet harbor {n}.mp4"])["file_id"]
        for n in ("new", "later")
    )
    csrf = sign_in(client)

    page = client.get(start_queue(client, "/files?video=unidentified")).text
    assert f'action="/files/{loose}/assign-decide"' in page
    assert "Assign &amp; keep, reject the others" in page
    assert f'name="reject" value="{first}:1"' in page
    assert f'name="reject" value="{second}:1"' in page
    assert f'action="/files/{loose}/assign-replace"' not in page  # Nothing accepted to replace.

    def decide(file_id: int, **data: Any) -> Any:
        body = {
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(file_id)["revision"]),
            "video_id": str(video),
            **data,
        }
        return client.post(f"/files/{file_id}/assign-decide", data=body, follow_redirects=False)

    # A file changed since the page was shown: nothing changes, not even the assignment.
    api.mutate("POST", f"/files/{second}/filenames", expected_revision=1, filenames=["x.mkv"])
    stale = decide(loose, assessment="kept", reject=[f"{first}:1", f"{second}:1"])
    assert stale.status_code == 409
    assert api.file(loose)["video_id"] is None
    assert api.file(first)["assessment"] == "unreviewed"

    # Only a kept file rejects the others.
    assert decide(loose, assessment="rejected", reject=[f"{first}:1"]).status_code == 422

    revisions = [f"{f}:{api.file(f)['revision']}" for f in (first, second)]
    kept = decide(loose, assessment="kept", reject=revisions, queue="1")
    assert kept.status_code == 303, kept.text
    assert kept.headers["location"] == f"/files/{later}?queue=1&done={loose}"
    assert (api.file(loose)["video_id"], api.file(loose)["assessment"]) == (video, "kept")
    assert [api.file(f)["assessment"] for f in (first, second)] == ["rejected", "rejected"]
    note = client.get(kept.headers["location"]).text
    assert f"v{video} Quiet Harbor</a>, kept" in note

    # Rejecting while identifying leaves the video's other files alone.
    rejected = decide(later, assessment="rejected")
    assert rejected.status_code == 303, rejected.text
    assert (api.file(later)["video_id"], api.file(later)["assessment"]) == (video, "rejected")
    assert api.file(loose)["assessment"] == "kept"


def test_identifying_replaces_an_accepted_file_through_the_preview(
    client: TestClient, api: Api
) -> None:
    video, (old, _) = _reviewable_video(api, "Night Ferry", "kept", "rejected")
    loose, later = (
        api.mutate("POST", "/files", filenames=[f"night ferry {n}.mp4"])["file_id"]
        for n in ("new", "later")
    )
    csrf = sign_in(client)

    page = client.get(start_queue(client, "/files?video=unidentified")).text
    assert f'name="old_file_id" value="{old}"' in page
    assert f"Assign &amp; keep, reject #{old}…" in page
    assert "reject the others" not in page

    def assign_replace(file_id: int) -> Any:
        body = {
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(file_id)["revision"]),
            "video_id": str(video),
            "old_file_id": str(old),
            "queue": "1",
        }
        return client.post(f"/files/{file_id}/assign-replace", data=body, follow_redirects=False)

    # The assignment is saved; the replacement waits for confirmation.
    preview = assign_replace(loose)
    assert preview.status_code == 200, preview.text
    assert "Review: replace" in preview.text
    assert (api.file(loose)["video_id"], api.file(loose)["assessment"]) == (video, "unreviewed")
    assert api.file(old)["assessment"] == "kept"
    back = f"/files/{later}?queue=1&amp;done={loose}"
    assert f'name="back" value="{back}"' in preview.text  # After confirming: the next file.
    assert f'<a href="/files/{loose}?queue=1">Cancel</a>' in preview.text

    token = re.search(r'name="preview_token" value="([^"]+)"', preview.text)
    assert token, preview.text
    committed = client.post(
        "/actions/commit",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "preview_token": token.group(1),
            "back": back.replace("&amp;", "&"),
        },
        follow_redirects=False,
    )
    assert committed.status_code == 303, committed.text
    assert committed.headers["location"] == f"/files/{later}?queue=1&done={loose}"
    assert api.file(loose)["assessment"] == "kept"
    assert api.file(old)["assessment"] == "rejected"

    # The new kept file is now the one a later file would replace.
    page = client.get(f"/files/{later}").text
    assert f'name="old_file_id" value="{loose}"' in page
    assert f'name="old_file_id" value="{old}"' not in page


def test_videos_have_no_origins(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    assert "origins" not in api.video(video)
    csrf = sign_in(client)
    main = client.get(f"/videos/{video}").text.split("<main>", 1)[1]
    assert "Origins" not in main
    response = client.post(
        f"/videos/{video}/origins",
        data={"csrf_token": csrf, "operation_id": str(uuid.uuid4()), "expected_revision": "1"},
        follow_redirects=False,
    )
    assert response.status_code in (404, 405)


def test_video_merge_preview_and_confirm(client: TestClient, api: Api) -> None:
    survivor = api.mutate("POST", "/videos", name="Video Title")["video_id"]
    duplicate = api.mutate("POST", "/videos", name="Video Title (2024)")["video_id"]
    file_id = api.mutate("POST", "/files", filenames=["x.mkv"], video_id=duplicate)["file_id"]
    csrf = sign_in(client)
    assert 'value="merge_video"' in client.get(f"/videos/{duplicate}").text
    preview = client.post(
        "/actions/preview",
        data={
            "csrf_token": csrf,
            "action": "merge_video",
            "video_id": str(duplicate),
            "survivor_video_id": str(survivor),
            "confirmed": "1",
            "back": f"/videos/{duplicate}",
        },
    )
    assert preview.status_code == 200
    assert "Survivor after merge" in preview.text
    token = re.search(r'name="preview_token" value="([^"]+)"', preview.text)
    assert token
    confirmed = client.post(
        "/actions/commit",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "preview_token": token.group(1),
            "back": f"/videos/{duplicate}",
        },
        follow_redirects=False,
    )
    assert confirmed.status_code == 303
    assert confirmed.headers["location"] == f"/videos/{survivor}"
    assert api.file(file_id)["video_id"] == survivor


def test_video_page_compares_unreviewed_with_kept(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    kept = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(HASH_A, 5000),
        technical={**technical(width=1920, height=1080), "bitrate_bps": 8_000_000},
        filenames=["v 1080p.mkv"],
        video_id=video,
        assessment="kept",
    )["file_id"]
    worse = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(HASH_B, 1000),
        technical={**technical(width=854, height=480), "bitrate_bps": 900_000},
        filenames=["v 480p.mp4"],
        video_id=video,
    )["file_id"]
    csrf = sign_in(client)

    home = client.get("/").text
    assert 'href="/videos?files=to_compare"' in home
    listed = client.get("/videos?files=to_compare").text
    assert f'href="/videos/{video}"' in listed

    page = client.get(f"/videos/{video}").text
    assert 'id="compare"' in page
    assert "8.0 Mbit/s" in page and "900 kbit/s" in page
    assert re.search(r'class="best">1920.1080 ▲', page)
    assert f"Keep #{worse}, reject #{kept}" in page
    assert f"Reject #{worse}" in page
    # Watching links carry only catalog file numbers, the accepted file on the left.
    assert f'href="videx-collector://compare?left={kept}&amp;right={worse}"' in page
    assert f"?left={worse}&amp;right={kept}" not in page

    # Rejecting the worse file returns to the video, and the panel is gone.
    response = client.post(
        f"/files/{worse}/assessment",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(worse)["revision"]),
            "assessment": "rejected",
            "back": f"/videos/{video}#compare",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/videos/{video}#compare"
    assert api.file(worse)["assessment"] == "rejected"
    assert 'id="compare"' not in client.get(f"/videos/{video}").text
    assert f'href="/videos/{video}"' not in client.get("/videos?files=to_compare").text

    # Keeping the new file goes through the replace preview with both files filled in.
    better = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint("c3" * 32, 9000),
        filenames=["v 4k.mkv"],
        video_id=video,
    )["file_id"]
    page = client.get(f"/videos/{video}").text
    assert f'name="replacement_file_id" value="{better}"' in page
    preview = client.post(
        "/actions/preview",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "action": "replace",
            "file_id": str(kept),
            "replacement_file_id": str(better),
            "back": f"/videos/{video}",
        },
    )
    assert preview.status_code == 200, preview.text


def test_compare_legend_is_the_same_with_and_without_accepted_files(
    client: TestClient, api: Api
) -> None:
    # Different words can wrap to a different number of lines, which moves the table when going
    # through the compare queue.
    def legend(assessment: str, n: int) -> str:
        video = api.mutate("POST", "/videos", name=f"Video {n}")["video_id"]
        for i, value in enumerate([assessment, "unreviewed"]):
            api.mutate(
                "POST",
                "/files",
                fingerprint=fingerprint(f"{n + i:064x}", 1000 * (n + i)),
                filenames=[f"f{n + i}.mkv"],
                video_id=video,
                assessment=value,
            )
        panel = client.get(f"/videos/{video}").text.split('id="compare"', 1)[1]
        return panel.split("<table>", 1)[0]

    sign_in(client)
    assert legend("kept", 1) == legend("unreviewed", 3)


def test_video_page_compares_unreviewed_files_with_each_other(client: TestClient, api: Api) -> None:
    def add(video: int, n: int, assessment: str = "unreviewed") -> int:
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    video = api.mutate("POST", "/videos", name="Fresh")["video_id"]
    lone = api.mutate("POST", "/videos", name="Lone")["video_id"]
    first, second, third = add(video, 1), add(video, 2), add(video, 3)
    add(lone, 4)
    csrf = sign_in(client)

    listed = client.get("/videos?files=to_compare").text
    assert f'href="/videos/{video}"' in listed
    assert f'href="/videos/{lone}"' not in listed
    assert 'id="compare"' not in client.get(f"/videos/{lone}").text

    page = client.get(f"/videos/{video}").text
    assert 'id="compare"' in page
    assert "or each other if none is accepted" in page
    assert f"Keep #{second}, reject the others" in page
    assert 'name="replacement_file_id"' not in page
    # With nothing accepted, each file can be watched beside each of the others.
    for left, right in [(first, second), (first, third), (second, first), (third, second)]:
        assert f"videx-collector://compare?left={left}&amp;right={right}" in page

    def keep(keep_id: int, reject_ids: list[int], revision: int | None = None) -> Any:
        data: dict[str, Any] = {
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "keep": f"{keep_id}:{revision or api.file(keep_id)['revision']}",
            "reject": [f"{r}:{api.file(r)['revision']}" for r in reject_ids],
            "back": f"/videos/{video}#compare",
        }
        return client.post(f"/videos/{video}/keep", data=data, follow_redirects=False)

    # A stale revision changes nothing.
    stale = keep(second, [first, third], revision=api.file(second)["revision"] + 1)
    assert stale.status_code == 409
    assert [api.file(f)["assessment"] for f in (first, second, third)] == ["unreviewed"] * 3

    response = keep(second, [first, third])
    assert response.status_code == 303
    assert response.headers["location"] == f"/videos/{video}#compare"
    assert [api.file(f)["assessment"] for f in (first, second, third)] == [
        "rejected",
        "kept",
        "rejected",
    ]
    assert 'id="compare"' not in client.get(f"/videos/{video}").text
    assert f'href="/videos/{video}"' not in client.get("/videos?files=to_compare").text

    # Files must still be unreviewed and belong to the video.
    other = add(lone, 5)
    assert keep(other, [first]).status_code == 409


def test_compare_panel_watches_unreviewed_files_beside_each_other_with_one_kept(
    client: TestClient, api: Api
) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    kept, first, second = (
        api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]
        for n, assessment in enumerate(("kept", "unreviewed", "unreviewed"), 1)
    )
    sign_in(client)

    page = client.get(f"/videos/{video}").text
    links = re.findall(r"videx-collector://compare\?left=(\d+)&amp;right=(\d+)", page)
    # Under each unreviewed file: the kept one first, then the other unreviewed one.
    assert sorted((int(left), int(right)) for left, right in links) == sorted(
        [(kept, first), (second, first), (kept, second), (first, second)]
    )
    for right in (first, second):
        assert next(int(left) for left, r in links if int(r) == right) == kept


def test_compare_panel_flags_durations_unlike_every_file_compared_with(
    client: TestClient, api: Api
) -> None:
    def add(video: int, n: int, seconds: float | None, assessment: str = "unreviewed") -> int:
        duration = None if seconds is None else int(seconds * 1_000_000)
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            technical=technical(duration=duration),
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    def flags(video: int) -> dict[int, str]:
        panel = client.get(f"/videos/{video}").text.split('id="compare"', 1)[1]
        cells = re.findall(r"<th>Duration</th>(.*?)</tr>", panel)[0]
        ids = [int(i) for i in re.findall(r'<th><a href="/files/(\d+)">', panel)]
        texts = re.findall(r"<td[^>]*>(.*?)</td>", cells)
        return {
            i: m.group(1)
            for i, text in zip(ids, texts, strict=True)
            if (m := re.search(r'class="warn"[^>]*>⚠ ([^<]+)<', text))
        }

    video = api.mutate("POST", "/videos", name="Durations")["video_id"]
    kept = add(video, 1, 120, "kept")
    longer = add(video, 2, 300, "needs_upgrade")  # Accepted files are never flagged.
    add(video, 3, 121.5)  # Within two seconds of the kept file.
    add(video, 4, 299)  # Matches one accepted file: enough.
    add(video, 5, None)  # Unknown: not judged.
    short = add(video, 6, 115)
    middle = add(video, 7, 200)  # Closer to the kept file than to the longer one.
    sign_in(client)

    page = client.get(f"/videos/{video}").text
    assert "⚠ marks a duration more than 2 seconds away" in page
    assert flags(video) == {
        short: f"5 s shorter than #{kept}",
        middle: f"1:20 longer than #{kept}",
    }
    assert longer not in flags(video)

    # With nothing accepted, unreviewed files are compared with each other, so both sides of a
    # mismatch are flagged.
    fresh = api.mutate("POST", "/videos", name="Fresh")["video_id"]
    a, b = add(fresh, 8, 100), add(fresh, 9, 160)
    assert flags(fresh) == {a: f"1:00 shorter than #{b}", b: f"1:00 longer than #{a}"}


def test_compare_panel_groups_files_of_similar_duration(client: TestClient, api: Api) -> None:
    numbers = itertools.count(1)

    def add(video: int, seconds: float | None, assessment: str = "unreviewed") -> int:
        n = next(numbers)
        duration = None if seconds is None else int(seconds * 1_000_000)
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            technical=technical(duration=duration),
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    def groups(name: str, *seconds: float | None, kept: float | None = None) -> list[str]:
        """The letter and colour number of each file's duration, in the order given, with that
        of a kept file last if there is one."""
        video = api.mutate("POST", "/videos", name=name)["video_id"]
        ids = [add(video, s) for s in seconds]
        if kept is not None:
            ids.append(add(video, kept, "kept"))
        panel = client.get(f"/videos/{video}").text.split('id="compare"', 1)[1]
        cells = re.findall(r"<th>Duration</th>(.*?)</tr>", panel)[0]
        shown = [int(i) for i in re.findall(r'<th><a href="/files/(\d+)">', panel)]
        marks = {}
        for i, (attrs, text) in zip(
            shown, re.findall(r"<td([^>]*)>(.*?)</td>", cells), strict=True
        ):
            letter = re.search(r'class="group-letter"[^>]*>(\w)<', text)
            colour = re.search(r'class="group group-(\d)"', attrs)
            assert (letter is None) == (colour is None)
            marks[i] = letter[1] + colour[1] if letter and colour else ""
        return [marks[i] for i in ids]

    sign_in(client)
    # No file is unlike every other, so none is flagged, but the split shows.
    assert groups("Split", 10, 10, 10, 12, 12) == ["A0", "A0", "A0", "B1", "B1"]
    # Accepted files are grouped too, and come first; unknown durations are left out.
    assert groups("Kept", 10, None, 12.4, kept=12) == ["B1", "", "A0", "A0"]
    # A file on its own has a letter, and the four colours repeat.
    assert groups("Apart", 10, 20, 30, 40, 50) == ["A0", "B1", "C2", "D3", "E0"]
    # Nothing to tell apart: one group, however many files.
    assert groups("Alike", 10, 10.5, 11, None) == ["", "", "", ""]
    assert groups("Unknown", None, None) == ["", ""]
    # A run longer than a second is split at its widest gap, not chained together.
    assert groups("Run", 10, 10.9, 11.1) == ["A0", "B1", "B1"]


def test_compare_panel_flags_codecs_unlike_every_file_compared_with(
    client: TestClient, api: Api
) -> None:
    def add(video: int, n: int, codec: str | None, assessment: str = "unreviewed") -> int:
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            technical=technical(codec=codec),
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    def flags(video: int) -> dict[int, str]:
        panel = client.get(f"/videos/{video}").text.split('id="compare"', 1)[1]
        cells = re.findall(r"<th>Codec</th>(.*?)</tr>", panel)[0]
        ids = [int(i) for i in re.findall(r'<th><a href="/files/(\d+)">', panel)]
        texts = re.findall(r"<td>(.*?)</td>", cells)
        return {
            i: m.group(1)
            for i, text in zip(ids, texts, strict=True)
            if (m := re.search(r'class="warn"[^>]*>⚠ ([^<]+)<', text))
        }

    video = api.mutate("POST", "/videos", name="Codecs")["video_id"]
    kept = add(video, 1, "h264", "kept")
    add(video, 2, "H264")  # Same codec, other case.
    hevc = add(video, 3, "hevc")
    add(video, 4, None)  # Unknown: not judged.
    sign_in(client)

    page = client.get(f"/videos/{video}").text
    assert "or a codec or scan type unlike, every file it is judged against" in page
    assert flags(video) == {hevc: f"#{kept} is h264"}

    # A codec shared with any one of the files compared with is enough.
    two = api.mutate("POST", "/videos", name="Two kept")["video_id"]
    old_h264, old_hevc = add(two, 5, "h264", "kept"), add(two, 6, "hevc", "kept")
    add(two, 7, "hevc")
    av1 = add(two, 8, "av1")
    assert flags(two) == {av1: f"#{old_h264} is h264, #{old_hevc} is hevc"}


def test_compare_panel_flags_scan_types_unlike_every_file_compared_with(
    client: TestClient, api: Api
) -> None:
    def add(video: int, n: int, scan: str | None, assessment: str = "unreviewed") -> int:
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            technical=technical(scan=scan),
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    def flags(video: int) -> dict[int, str]:
        panel = client.get(f"/videos/{video}").text.split('id="compare"', 1)[1]
        cells = re.findall(r"<th>Scan</th>(.*?)</tr>", panel)[0]
        ids = [int(i) for i in re.findall(r'<th><a href="/files/(\d+)">', panel)]
        texts = re.findall(r"<td>(.*?)</td>", cells)
        return {
            i: m.group(1)
            for i, text in zip(ids, texts, strict=True)
            if (m := re.search(r'class="warn"[^>]*>⚠ ([^<]+)<', text))
        }

    video = api.mutate("POST", "/videos", name="Scans")["video_id"]
    kept = add(video, 1, "interlaced", "kept")
    add(video, 2, "interlaced")
    progressive = add(video, 3, "progressive")
    add(video, 4, None)  # Unknown: not judged.
    sign_in(client)
    assert flags(video) == {progressive: f"#{kept} is interlaced"}

    # With nothing accepted, unreviewed files are compared with each other, so both sides of a
    # mismatch are flagged.
    fresh = api.mutate("POST", "/videos", name="Fresh scans")["video_id"]
    a, b = add(fresh, 5, "interlaced"), add(fresh, 6, "progressive")
    assert flags(fresh) == {a: f"#{b} is progressive", b: f"#{a} is interlaced"}


def test_compare_panel_marks_files_with_the_same_video_stream(client: TestClient, api: Api) -> None:
    def add(
        video: int,
        n: int,
        stream: int | None,
        assessment: str = "unreviewed",
        **values: Any,
    ) -> int:
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            technical={**technical(**values), "video_stream_bytes": stream},
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    def row(video: int) -> dict[int, str]:
        panel = client.get(f"/videos/{video}").text.split('id="compare"', 1)[1]
        cells = re.findall(r"<th>Video stream</th>(.*?)</tr>", panel)[0]
        ids = [int(i) for i in re.findall(r'<th><a href="/files/(\d+)">', panel)]
        texts = [re.sub(r"<[^>]+>", "", t) for t in re.findall(r"<td[^>]*>(.*?)</td>", cells)]
        return dict(zip(ids, texts, strict=True))

    video = api.mutate("POST", "/videos", name="Streams")["video_id"]
    kept = add(video, 1, 2048, "kept")
    a = add(video, 2, 2048)
    b = add(video, 3, 2048, codec="HEVC", duration=120_500_000)
    other_size = add(video, 4, 2049)
    other_codec = add(video, 5, 2048, codec="h264")
    unmeasured, unmeasured_too = add(video, 6, None), add(video, 7, None)
    sign_in(client)
    assert row(video) == {
        kept: "A 2.0 KiB",  # Only unreviewed files name the others.
        a: f"A 2.0 KiB = same as #{kept}, #{b}",
        b: f"A 2.0 KiB = same as #{kept}, #{a}",
        other_size: "2.0 KiB",
        other_codec: "2.0 KiB",
        unmeasured: "—",
        unmeasured_too: "—",
    }

    # Each group has its own letter and colour, in the order the groups are shown.
    groups = api.mutate("POST", "/videos", name="Groups")["video_id"]
    c, d, e, f = (
        add(groups, n, size) for n, size in ((8, 4096), (9, 3072), (10, 4096), (11, 3072))
    )
    assert row(groups) == {
        c: f"A 4.0 KiB = same as #{e}",
        d: f"B 3.0 KiB = same as #{f}",
        e: f"A 4.0 KiB = same as #{c}",
        f: f"B 3.0 KiB = same as #{d}",
    }
    page = client.get(f"/videos/{groups}").text
    assert re.findall(r'<td class="group group-(\d)">', page) == ["0", "1", "0", "1"]

    # Two accepted files with one stream are not a decision left to make, so are not marked.
    decided = api.mutate("POST", "/videos", name="Decided")["video_id"]
    g, h = add(decided, 12, 2048, "kept"), add(decided, 13, 2048, "kept")
    new = add(decided, 14, 4096)
    assert row(decided) == {g: "2.0 KiB", h: "2.0 KiB", new: "4.0 KiB"}


def test_compare_panel_lists_unreviewed_files_best_first(client: TestClient, api: Api) -> None:
    def add(
        video: int, n: int, size: tuple[int, int] | None, bitrate: int | None, assessment: str
    ) -> int:
        width, height = size or (None, None)
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}", 1000 * n),
            technical={**technical(width=width, height=height), "bitrate_bps": bitrate},
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    video = api.mutate("POST", "/videos", name="Order")["video_id"]
    kept = add(video, 1, (640, 360), 900_000, "kept")
    unknown = add(video, 2, None, 5_000_000, "unreviewed")
    small = add(video, 3, (1280, 720), 9_000_000, "unreviewed")
    large_low = add(video, 4, (1920, 1080), 2_000_000, "unreviewed")
    no_bitrate = add(video, 5, (1920, 1080), None, "unreviewed")
    large_high = add(video, 6, (1920, 1080), 4_000_000, "unreviewed")
    sign_in(client)

    panel = client.get(f"/videos/{video}").text.split('id="compare"', 1)[1]
    ids = [int(i) for i in re.findall(r'<th><a href="/files/(\d+)">', panel)]
    # Accepted files first; then most pixels, then highest bitrate, unknown values last.
    assert ids == [kept, large_high, large_low, no_bitrate, small, unknown]


def test_compare_queue_moves_on_when_a_video_is_done(client: TestClient, api: Api) -> None:
    def add(video: int, n: int, assessment: str = "unreviewed") -> int:
        return api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{n:064x}"),
            filenames=[f"f{n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]

    a, b, c = (api.mutate("POST", "/videos", name=f"Show {x}")["video_id"] for x in "abc")
    add(a, 1, "kept")
    a_new, a_other = add(a, 2), add(a, 3)
    b_old, b_new = add(b, 4, "kept"), add(b, 5)
    add(c, 6)  # Unreviewed, but nothing kept to compare with.
    csrf = sign_in(client)

    listing = client.get("/videos?files=to_compare").text
    assert "Compare one by one" in listing
    assert "Compare one by one" not in client.get("/videos").text

    opened = start_queue(client, "/videos?files=to_compare")
    assert opened == f"/videos/{a}?queue=1"
    page = client.get(opened).text
    assert "Videos to compare · 1 of 2 · 2 left" in page
    assert f'href="/videos/{b}?queue=1">Skip' in page
    decided = f"/videos/{a}/decided?queue=1"
    assert f'value="{decided}"' in page
    assert 'class="queue' not in client.get(f"/videos/{a}").text

    def reject(file_id: int, back: str) -> str:
        response = client.post(
            f"/files/{file_id}/assessment",
            data={
                "csrf_token": csrf,
                "operation_id": str(uuid.uuid4()),
                "expected_revision": str(api.file(file_id)["revision"]),
                "assessment": "rejected",
                "back": back,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        return response.headers["location"]

    # One unreviewed file is left on a: the queue stays on it.
    assert reject(a_new, decided) == decided
    stay = client.get(decided, follow_redirects=False)
    assert stay.headers["location"] == opened
    assert "Videos to compare · 1 of 2 · 2 left" in client.get(opened).text

    # The last one: on to b, with a note about a.
    reject(a_other, decided)
    moved = client.get(decided, follow_redirects=False)
    assert moved.status_code == 303
    assert moved.headers["location"] == f"/videos/{b}?queue=1&done={a}"
    page = client.get(moved.headers["location"]).text
    assert "Videos to compare · 2 of 2 · 1 left" in page
    assert "has no files left to compare" in page
    # Going back shows a itself, not b again.
    back_on_a = client.get(opened, follow_redirects=False)
    assert back_on_a.status_code == 200
    assert "Show a" in back_on_a.text and "has no files left" not in back_on_a.text

    # Keeping b's new file through the replace preview finishes the queue.
    back = f"/videos/{b}/decided?queue=1"
    preview = client.post(
        "/actions/preview",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "action": "replace",
            "file_id": str(b_old),
            "replacement_file_id": str(b_new),
            "back": back,
        },
    )
    token = re.search(r'name="preview_token" value="([^"]+)"', preview.text)
    assert token, preview.text
    committed = client.post(
        "/actions/commit",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "preview_token": token.group(1),
            "back": back,
        },
        follow_redirects=False,
    )
    assert committed.headers["location"] == back
    last = client.get(back, follow_redirects=False)
    assert last.headers["location"] == f"/videos/{b}?queue=1"
    assert "No more videos to compare" in client.get(last.headers["location"]).text


TIMES = chr(0xD7)  # The multiplication sign the gap score is written with.


def _compare_file(
    api: Api, video: int, n: int, assessment: str = "unreviewed", **measures: Any
) -> int:
    """A file of ``video`` with the given width, height, bitrate, codec and size (``None`` for
    an unknown size)."""
    width, height = measures.get("width", 1920), measures.get("height", 1080)
    return api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(f"{n:064x}", measures.get("size", 1000)),
        technical={
            **technical(codec=measures.get("codec", "hevc"), width=width, height=height),
            "bitrate_bps": measures.get("bitrate", 5_000_000),
        },
        filenames=[f"f{n}.mkv"],
        video_id=video,
        assessment=assessment,
    )["file_id"]


def test_compare_queue_keeps_the_list_filters(client: TestClient, api: Api) -> None:
    clip = api.mutate("POST", "/videos", name="Clip", clip_classification="clip")["video_id"]
    full = api.mutate("POST", "/videos", name="Full", clip_classification="not_clip")["video_id"]
    other = api.mutate("POST", "/videos", name="Other", clip_classification="not_clip")["video_id"]
    for n, video in enumerate((clip, full, other)):
        _compare_file(api, video, 2 * n + 1, "kept")
        _compare_file(api, video, 2 * n + 2)
    sign_in(client)

    opened = start_queue(client, "/videos?files=to_compare&clip=not_clip")
    assert opened == f"/videos/{full}?queue=1"
    page = client.get(opened).text
    assert "Videos to compare · 1 of 2 · 2 left" in page
    assert f'href="/videos/{other}?queue=1">Skip' in page
    assert 'href="/videos?clip=not_clip&amp;files=to_compare">Back to list' in page
    # The last video of the filtered list ends the queue, though the clip still waits.
    last = client.get(f"/videos/{other}?queue=1").text
    assert "End of the list" in last

    clips = client.get(start_queue(client, "/videos?files=to_compare&clip=without_source")).text
    assert "Videos to compare · 1 of 1 · 1 left" in clips
    assert "Back to list" in clips and "clip=without_source" in clips
    # An unknown clip filter is ignored rather than matching nothing.
    assert "· 3 left" in client.get(start_queue(client, "/videos?files=to_compare&clip=x")).text


def test_compare_list_ranks_easy_calls_first(client: TestClient, api: Api) -> None:
    def video(name: str) -> int:
        return api.mutate("POST", "/videos", name=name)["video_id"]

    big, close, trade, codecs, sharper, fresh, same = (
        video(name) for name in ("Big", "Close", "Trade", "Codecs", "Sharper", "Fresh", "Same")
    )
    hd = {"width": 1280, "height": 720}
    uhd = {"width": 3840, "height": 2160}
    _compare_file(api, big, 1, "kept", bitrate=8_000_000)
    _compare_file(api, big, 2, bitrate=2_000_000, **hd)  # The larger of 2.25 and 4
    _compare_file(api, close, 3, "kept")
    _compare_file(api, close, 4, bitrate=4_000_000)  # 1 and 1.25
    # More pixels but a lower bitrate of the same codec: a trade-off, not an easy call.
    _compare_file(api, trade, 5, "kept", bitrate=3_000_000)
    _compare_file(api, trade, 6, **hd)
    # Bitrates of different codecs are not compared, so only the pixels count.
    _compare_file(api, codecs, 7, "kept", codec="h264", bitrate=8_000_000)
    _compare_file(api, codecs, 8, codec="hevc", bitrate=4_000_000)
    _compare_file(api, sharper, 9, "needs_upgrade", codec="h264", bitrate=12_000_000, **hd)
    _compare_file(api, sharper, 10, codec="hevc", bitrate=10_000_000, **uhd)  # 9, no bitrate
    # Nothing accepted yet: the unreviewed files against each other.
    _compare_file(api, fresh, 11, bitrate=6_000_000)
    _compare_file(api, fresh, 12, bitrate=3_000_000)
    _compare_file(api, fresh, 13, bitrate=3_000_000, **hd)  # The larger of 2.25 and 2
    # Rejected files do not count.
    _compare_file(api, same, 14, "kept")
    _compare_file(api, same, 15)
    _compare_file(api, same, 16, "rejected", bitrate=500_000, **hd)
    sign_in(client)

    listing = client.get("/videos?files=to_compare").text
    # The first click puts the biggest gaps first.
    assert 'href="/videos?files=to_compare&amp;sort=gap&amp;dir=desc">Easy call</a>' in listing
    rows = {
        int(m[0]): m[1]
        for m in re.findall(
            r'<td><a href="/videos/(\d+)">v\d+</a></td>(.*?)</tr>', listing, re.DOTALL
        )
    }
    assert f">{TIMES}4.0</span>" in rows[big] and "#1 vs #2" in rows[big]
    assert f"2.25{TIMES} the pixels, 4.00{TIMES} the bitrate" in rows[big]
    assert f">{TIMES}1.2</span>" in rows[close]
    assert f">{TIMES}9.0</span>" in rows[sharper]
    assert "bitrates not compared" in rows[sharper]
    assert f">{TIMES}2.2</span>" in rows[fresh] and "#11 vs #13" in rows[fresh]
    for blank in (trade, codecs, same):
        assert TIMES not in rows[blank]
    assert "Easy call" not in client.get("/videos").text

    ranked = client.get("/videos?files=to_compare&sort=gap&dir=desc").text
    order = [int(m) for m in re.findall(r'<td><a href="/videos/(\d+)">v', ranked)]
    assert order[:4] == [sharper, big, fresh, close]
    assert set(order[4:]) == {trade, codecs, same}
    # Going one by one follows the ranking.
    opened = start_queue(client, "/videos?files=to_compare&sort=gap&dir=desc")
    assert opened == f"/videos/{sharper}?queue=1"
    assert f'href="/videos/{big}?queue=1">Skip' in client.get(opened).text


def test_compare_list_has_its_own_heading_and_sorts(client: TestClient, api: Api) -> None:
    first = api.mutate("POST", "/videos", name="First")["video_id"]
    second = api.mutate("POST", "/videos", name="Second")["video_id"]
    for video in (first, second):
        _compare_file(api, video, video * 2, "kept")
        _compare_file(api, video, video * 2 + 1)
    sign_in(client)

    page = client.get("/videos?files=to_compare").text
    assert "<h1>Videos with files to compare</h1>" in page
    assert "<title>Videos with files to compare · Videx</title>" in page
    both = client.get("/videos?files=to_compare&clip=without_source").text
    assert "<h1>Clips without a known source with files to compare</h1>" in both

    # Only this list shows these columns, so leaving it for another drops the sort and direction.
    for sort in ("gap", "unreviewed", "unreviewed_size", "same_stream", "newest"):
        for files in ("", "&files=any"):
            page = client.get(f"/videos?sort={sort}&dir=desc{files}").text
            assert "<h1>Videos</h1>" in page
            assert [int(m) for m in re.findall(r'<td><a href="/videos/(\d+)">v', page)] == [
                first,
                second,
            ]
            assert f"sort={sort}" not in page and 'name="sort"' not in page
    # A sort on a column every list has is kept.
    page = client.get("/videos?sort=name&dir=desc").text
    assert '<input type="hidden" name="sort" value="name">' in page


def test_compare_list_shows_and_sorts_what_is_left_to_decide(client: TestClient, api: Api) -> None:
    def video(name: str) -> int:
        return api.mutate("POST", "/videos", name=name)["video_id"]

    gib = 1024**3
    pair, many, unknown = video("Pair"), video("Many"), video("Unknown")
    _compare_file(api, pair, 1, "kept", size=9 * gib)
    _compare_file(api, pair, 2, size=3 * gib)
    _compare_file(api, many, 3, "kept", size=gib)
    _compare_file(api, many, 4, size=gib // 2)
    _compare_file(api, many, 5, size=gib // 2)
    _compare_file(api, many, 6, "rejected", size=20 * gib)  # Decided: not counted.
    _compare_file(api, unknown, 7, "kept")
    _compare_file(api, unknown, 8, size=None)
    _compare_file(api, unknown, 9, size=None)
    sign_in(client)

    listing = client.get("/videos?files=to_compare").text
    # The first click puts the most left to decide first.
    assert 'href="/videos?files=to_compare&amp;sort=unreviewed&amp;dir=desc">Unreviewed</a>' in (
        listing
    )
    assert (
        'href="/videos?files=to_compare&amp;sort=unreviewed_size&amp;dir=desc">Unreviewed size</a>'
        in listing
    )
    rows = {
        int(m[0]): m[1]
        for m in re.findall(
            r'<td><a href="/videos/(\d+)">v\d+</a></td>(.*?)</tr>', listing, re.DOTALL
        )
    }
    assert '<td data-label="Unreviewed">1</td>' in rows[pair] and "3.0 GiB" in rows[pair]
    assert '<td data-label="Unreviewed">2</td>' in rows[many] and "1.0 GiB" in rows[many]
    assert (
        '<td data-label="Unreviewed">2</td>' in rows[unknown]
        and ">2 unknown</span>" in rows[unknown]
    )
    assert "Unreviewed size" not in client.get("/videos").text

    def order(query: str) -> list[int]:
        page = client.get(f"/videos?files=to_compare&{query}").text
        return [int(m) for m in re.findall(r'<td><a href="/videos/(\d+)">v', page)]

    assert order("sort=unreviewed&dir=desc") == [unknown, many, pair]
    assert order("sort=unreviewed") == [pair, many, unknown]
    # Unknown sizes sort last either way.
    assert order("sort=unreviewed_size&dir=desc") == [pair, many, unknown]
    assert order("sort=unreviewed_size") == [many, pair, unknown]
    # Going one by one follows the sort.
    opened = start_queue(client, "/videos?files=to_compare&sort=unreviewed_size&dir=desc")
    assert opened == f"/videos/{pair}?queue=1"
    assert f'href="/videos/{many}?queue=1">Skip' in client.get(opened).text


def test_compare_list_counts_files_with_the_same_video_stream(client: TestClient, api: Api) -> None:
    minute = 60_000_000
    number = iter(range(1, 100))

    def video(name: str, *streams: tuple[int | None, str | None, int | None, str]) -> int:
        """A video with a file per (stream size, codec, duration, assessment)."""
        video_id = api.mutate("POST", "/videos", name=name)["video_id"]
        for size, codec, duration, assessment in streams:
            n = next(number)
            api.mutate(
                "POST",
                "/files",
                fingerprint=fingerprint(f"{n:064x}", 1000 * n),
                technical={
                    **technical(codec=codec, duration=duration),
                    "video_stream_bytes": size,
                },
                filenames=[f"f{n}.mkv"],
                video_id=video_id,
                assessment=assessment,
            )
        return video_id

    new = "unreviewed"
    base = (500, "hevc", 60 * minute, "kept")
    one = video("One", base, (500, "HEVC", 60 * minute, new), (501, "hevc", 60 * minute, new))
    pair = video("Pair", (700, "h264", minute, new), (700, "h264", minute, new))
    unknown = video("Unknown codec, duration", base, (500, None, None, new))
    # 2% of the longer duration is the limit, and 2 seconds for short videos.
    near = video("Near", base, (500, "hevc", 60 * minute - 72_000_000, new))
    far = video("Far", base, (500, "hevc", 60 * minute - 72_000_001, new))
    longer = video("Longer", (500, "hevc", 98 * minute, "kept"), (500, "hevc", 100 * minute, new))
    short = video("Short", (5, "hevc", 10_000_000, "kept"), (5, "hevc", 12_000_000, new))
    codec = video("Codec", base, (500, "h264", 60 * minute, new))
    unmeasured = video("None", (None, "hevc", minute, "kept"), (None, "hevc", minute, new))
    # A rejected file is not compared with.
    rejected = video(
        "Rejected",
        base,
        (900, "hevc", minute, "rejected"),
        (900, "hevc", minute, new),
    )
    sign_in(client)

    listing = client.get("/videos?files=to_compare").text
    assert "sort=same_stream&amp;dir=desc" in listing
    shown: dict[int, str] = {}
    for video_id, row in re.findall(
        r'<td><a href="/videos/(\d+)">v\d+</a></td>(.*?)</tr>', listing, re.DOTALL
    ):
        last = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)[-1]
        shown[int(video_id)] = re.sub(r"<[^>]+>", "", last)
        # The Compare panel marks files in exactly the videos counted here.
        panel = client.get(f"/videos/{video_id}").text.split('id="compare"', 1)[1]
        assert str(panel.count("same as #") or "") == shown[int(video_id)].split(" of ")[0]
    assert shown == {
        one: "1 of 2",
        pair: "2 of 2",
        unknown: "1 of 1",
        near: "1 of 1",
        far: "",
        longer: "1 of 1",
        short: "1 of 1",
        codec: "",
        unmeasured: "",
        rejected: "",
    }
    assert "Same stream" not in client.get("/videos").text

    def order(query: str) -> list[int]:
        page = client.get(f"/videos?files=to_compare&{query}").text
        return [int(m) for m in re.findall(r'<td><a href="/videos/(\d+)">v', page)]

    blank = {far, codec, unmeasured, rejected}
    assert order("sort=same_stream&dir=desc")[0] == pair
    # Videos without a match come last either way.
    assert set(order("sort=same_stream&dir=desc")[-4:]) == blank
    assert set(order("sort=same_stream")[-4:]) == blank
    # Going one by one follows the sort.
    opened = start_queue(client, "/videos?files=to_compare&sort=same_stream&dir=desc")
    assert opened == f"/videos/{pair}?queue=1"


def test_compare_list_sorts_by_the_newest_file(
    client: TestClient, api: Api, services: Services, clock: Clock
) -> None:
    def video(name: str) -> int:
        return api.mutate("POST", "/videos", name=name)["video_id"]

    early, late, middle = video("Early"), video("Late"), video("Middle")
    _compare_file(api, late, 1, "kept")
    _compare_file(api, early, 2, "kept")
    early_newest = _compare_file(api, early, 3)
    _compare_file(api, middle, 4)
    clock.advance(days=1)
    middle_newest = _compare_file(api, middle, 5, "kept")  # Accepted files count too.
    clock.advance(days=1)
    late_newest = _compare_file(api, late, 6)
    _compare_file(api, early, 7, "rejected")  # Decided against: not counted.
    sign_in(client)

    # As files from before the date was recorded: estimated from an origin, or without a date.
    with services.database.write() as session:
        session.get_one(FileAddition, middle_newest).estimated = True
        session.delete(session.get_one(FileAddition, early_newest))

    def newest(query: str) -> list[tuple[int, int, str]]:
        page = client.get(f"/videos?files=to_compare&{query}").text
        rows = re.findall(
            r'<td><a href="/videos/(\d+)">v.*?data-label="Newest file">'
            r'<a href="/files/(\d+)" title="File #\2[^"]*">([^<]*)</a></td>',
            page,
            re.DOTALL,
        )
        return [(int(video_id), int(file_id), shown) for video_id, file_id, shown in rows]

    # The first click puts the latest additions first.
    assert 'href="/videos?files=to_compare&amp;sort=newest&amp;dir=desc">Newest file</a>' in (
        client.get("/videos?files=to_compare").text
    )
    ranked = [
        (late, late_newest, "2026-11-16"),
        (middle, middle_newest, f"{chr(0x2248)} 2026-11-15"),
        (early, early_newest, f"#{early_newest}"),
    ]
    assert newest("sort=newest&dir=desc") == ranked
    assert newest("sort=newest") == ranked[::-1]
    assert "Newest file" not in client.get("/videos").text
    # So does the file's own page.
    assert ">Added 2026-11-16 12:00:00 UTC<" in client.get(f"/files/{late_newest}").text
    assert ">Added about 2026-11-15 12:00:00 UTC<" in client.get(f"/files/{middle_newest}").text
    assert ">Added " not in client.get(f"/files/{early_newest}").text
    # Going one by one follows the sort.
    opened = start_queue(client, "/videos?files=to_compare&sort=newest&dir=desc")
    assert opened == f"/videos/{late}?queue=1"
    assert f'href="/videos/{middle}?queue=1">Skip' in client.get(opened).text


def test_file_lists_show_and_sort_by_the_date_added(
    client: TestClient, api: Api, services: Services, clock: Clock
) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    unknown = _compare_file(api, video, 1)
    estimated = _compare_file(api, video, 2)
    clock.advance(days=1)
    exact = _compare_file(api, video, 3)
    with services.database.write() as session:
        session.delete(session.get_one(FileAddition, unknown))
        session.get_one(FileAddition, estimated).estimated = True
    sign_in(client)

    # The first click puts the latest additions first, also among files without a date.
    ranked = [(exact, "2026-11-15"), (estimated, f"{chr(0x2248)} 2026-11-14"), (unknown, "")]
    for path, prefix, fragment in (("/files", "", ""), (f"/videos/{video}", "files_", "#files")):
        query = f"{path}?{prefix}sort=added&amp;{prefix}dir=desc"
        assert f'href="{query}{fragment}">Added</a>' in client.get(path).text
        page = client.get(html.unescape(query)).text
        rows = re.findall(
            r'<tr class="a-.*?href="/files/(\d+)".*?data-label="Added">(.*?)</td>', page, re.DOTALL
        )
        shown = [(int(file_id), re.sub(r"<[^>]+>", "", cell)) for file_id, cell in rows]
        assert shown == ranked
        assert 'title="Added 2026-11-15 12:00:00 UTC"' in page
        assert 'title="Added about 2026-11-14 12:00:00 UTC. Estimated' in page


def test_compare_queue_puts_the_comparison_first(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    _compare_file(api, video, 1, "kept")
    new = _compare_file(api, video, 2)
    _compare_file(api, video, 3, "rejected")
    sign_in(client)

    page = client.get(f"/videos/{video}").text
    assert "<h2>Files</h2>" in page
    assert page.index("<h2>Files</h2>") < page.index('id="compare"')
    assert "<summary>All files" not in page

    opened = start_queue(client, "/videos?files=to_compare")
    assert opened == f"/videos/{video}?queue=1"
    queued = client.get(opened).text
    assert "<h2>Files</h2>" not in queued
    compare_at = queued.index('id="compare"')
    assert compare_at < queued.index("<summary>All files (3)</summary>")
    assert compare_at < queued.index("<summary>Components and references</summary>")
    # The files table is still there, folded away, with the detach buttons.
    assert f"Detach file #{new} from this video" in queued
    # The choices carry the same weight: nothing suggests which one to make.
    decide = queued.split("<th>Decide</th>", 1)[1].split("</tr>", 1)[0]
    assert decide.count('class="small plain"') == 2
    assert "danger" not in decide
    # Once nothing is left to compare, the page is laid out as usual.
    nothing = api.mutate("POST", "/videos", name="Empty")["video_id"]
    assert "<h2>Files</h2>" in client.get(f"/videos/{nothing}?queue=1").text


def test_a_browser_form_and_the_api_share_one_receipt(client: TestClient, api: Api) -> None:
    """The same command keeps one operation kind, so a retry through either one replays."""
    csrf = sign_in(client)
    operation_id = str(uuid.uuid4())
    created = client.post(
        "/videos",
        data={"name": "Shared", "operation_id": operation_id, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert created.status_code == 303
    replay = api.send("POST", "/videos", {"operation_id": operation_id, "name": "Shared"})
    assert replay.status_code == 200, replay.text
    assert replay.headers["Idempotency-Replayed"] == "true"
    ack = replay.json()
    assert ack["operation_kind"] == "video.create.v1"
    assert created.headers["location"] == f"/videos/{ack['result']['video_id']}"


@pytest.mark.parametrize(
    "value",
    ["/files", "/videos/3/decided?queue=1", "/files?q=a%2Fb#compare"],
)
def test_local_path_keeps_paths_on_this_site(value: str) -> None:
    assert local_path(value, "/default") == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "files",
        "https://evil.example/",
        "javascript:alert(1)",
        "//evil.example/",
        "///evil.example/",
        "/\\evil.example/",
        "/\t/evil.example/",
        "/\n/evil.example/",
        # Not valid as addresses, so parsing them fails.
        "//[",
        "http://[evil.example/",
        "//evil\uff0fexample/",
    ],
)
def test_local_path_refuses_anything_that_could_leave_the_site(value: str | None) -> None:
    assert local_path(value, "/default") == "/default"


def test_see_other_only_redirects_on_this_site() -> None:
    assert see_other("/videos/1").headers["location"] == "/videos/1"
    assert see_other("//evil.example/").headers["location"] == "/"


def test_video_files_table_is_sortable(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    a = _compare_file(api, video, 1, "kept", size=2000, codec="h264", bitrate=3_000_000)
    b = _compare_file(api, video, 2, size=3000, codec="hevc", bitrate=1_000_000)
    c = _compare_file(api, video, 3, size=None, codec="av1", bitrate=2_000_000, width=1280)
    sign_in(client)

    def order(page: str) -> list[int]:
        return [int(i) for i in re.findall(r'<td><a href="/files/(\d+)">#', page)]

    path = f"/videos/{video}"
    page = client.get(path).text
    assert order(page) == [a, b, c]
    assert f'href="{path}?files_sort=size#files">Size</a>' in page
    assert f'href="{path}?files_sort=id&amp;files_dir=desc#files"' in page
    for query, expected in {
        "files_dir=desc": [c, b, a],
        "files_sort=size&files_dir=desc": [b, a, c],  # An unknown size comes last either way.
        "files_sort=size": [a, b, c],
        "files_sort=bitrate": [b, c, a],
        "files_sort=codec": [c, a, b],
        "files_sort=resolution": [c, a, b],
        "files_sort=assessment": [a, b, c],
        "files_sort=bogus": [a, b, c],
    }.items():
        assert order(client.get(f"{path}?{query}").text) == expected, query


def test_video_files_table_hides_rejected_files(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    kept = _compare_file(api, video, 1, "kept", size=2000)
    new = _compare_file(api, video, 2, size=3000)
    rejected = _compare_file(api, video, 3, "rejected", size=1000)
    superseded = _compare_file(api, video, 4, "superseded", size=4000)
    sign_in(client)
    path = f"/videos/{video}"

    def order(page: str) -> list[int]:
        return [int(i) for i in re.findall(r'<td><a href="/files/(\d+)">#', page)]

    def link(page: str, label: str) -> str:
        match = re.search(rf'href="([^"]*)">{label}</a>', page)
        assert match, label
        return html.unescape(match.group(1))

    page = client.get(path).text
    assert order(page) == [kept, new, superseded]
    assert "1 rejected file hidden." in page
    assert link(page, "Show all files") == f"{path}?files_show=all#files"

    # Showing all files keeps the order, and sorting keeps them all shown.
    page = client.get(f"{path}?files_sort=size").text
    assert order(page) == [kept, new, superseded]
    shown = client.get(link(page, "Show all files")).text
    assert order(shown) == [rejected, kept, new, superseded]
    assert "hidden." not in shown
    assert link(shown, "Hide rejected files") == f"{path}?files_sort=size#files"
    assert link(shown, "Codec") == f"{path}?files_show=all&files_sort=codec#files"

    # In the compare queue, where the table is folded away, it opens and the queue carries on.
    page = client.get(start_queue(client, "/videos?files=to_compare")).text
    shown = client.get(link(page, "Show all files")).text
    assert '<details class="panel" open>\n  <summary>All files (4)' in shown
    assert "Videos to compare" in shown
    assert rejected in order(shown)
    hidden = client.get(link(shown, "Hide rejected files")).text
    assert '<details class="panel" open>\n  <summary>All files (4)' in hidden
    assert rejected not in order(hidden)


def test_video_files_table_with_only_rejected_files_or_none(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    sign_in(client)
    page = client.get(f"/videos/{video}").text
    assert "No files assigned." in page
    assert "Show all files" not in page

    _compare_file(api, video, 1, "kept")
    assert "Show all files" not in client.get(f"/videos/{video}").text

    only = api.mutate("POST", "/videos", name="Rejected")["video_id"]
    for n in (2, 3):
        _compare_file(api, only, n, "rejected")
    page = client.get(f"/videos/{only}").text
    assert "Every file is rejected." in page
    assert "No files assigned." not in page
    assert "2 rejected files hidden." in page


def test_sorting_files_keeps_the_compare_queue(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="V")["video_id"]
    _compare_file(api, video, 1, "kept", bitrate=9_000_000)
    _compare_file(api, video, 2)
    sign_in(client)
    path = f"/videos/{video}"
    page = client.get(start_queue(client, "/videos?files=to_compare&sort=gap&dir=desc")).text
    closed, opened = (
        f'<details class="panel"{state}>\n  <summary>All files' for state in ("", " open")
    )
    assert closed in page
    match = re.search(r'href="([^"]*files_sort=size[^"]*)"', page)
    assert match
    link = html.unescape(match.group(1))
    assert link == f"{path}?queue=1&files_sort=size#files"
    # The table folds away in the queue; sorting it leaves it open, and the queue carries on.
    page = client.get(link.removesuffix("#files")).text
    assert opened in page
    assert "Videos to compare" in page


def test_file_page_leads_with_the_filename_and_folds_the_fingerprint_correction(
    client: TestClient, api: Api
) -> None:
    video = api.mutate("POST", "/videos", name="Movie")["video_id"]
    complete = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(),
        filenames=["movie.mkv"],
        video_id=video,
        assessment="needs_upgrade",
    )["file_id"]
    provisional = api.mutate("POST", "/files", filenames=["loose.mkv"])["file_id"]
    sign_in(client)

    page = client.get(f"/files/{complete}").text
    assert f"<title>File #{complete} movie.mkv · Videx</title>" in page
    assert f'<span class="muted">File #{complete}</span> movie.mkv</h1>' in page
    assert '<span class="pill a-needs_upgrade">needs upgrade</span>' in page
    assert "<summary>Correct fingerprint</summary>" in page
    assert 'value="correct_fingerprint"' in page
    # Nothing else to do with an only file, so no empty Actions section, nor a pointer to it.
    assert "<h2>Actions</h2>" not in page and "Use the actions below" not in page

    page = client.get(f"/files/{provisional}").text  # Completing it is the usual next step.
    assert "<h2>Actions</h2>" in page and 'value="complete_fingerprint"' in page
    assert "Correct fingerprint" not in page


def test_video_page_lists_components_and_references_without_repeating_files(
    client: TestClient, api: Api
) -> None:
    part = api.mutate("POST", "/videos", name="Part")["video_id"]
    whole = api.mutate(
        "POST",
        "/videos",
        name="Whole",
        components=[{"component_video_id": part, "position": 3, "notes": "First half"}],
    )["video_id"]
    api.mutate("POST", "/files", filenames=["part.mkv"], video_id=part)
    alone = api.mutate("POST", "/videos", name="Alone")["video_id"]
    api.mutate("POST", "/files", filenames=["alone.mkv"], video_id=alone)
    sign_in(client)

    page = client.get(f"/videos/{whole}").text
    row = f'<td>3</td><td><a href="/videos/{part}">v{part} Part</a></td>'
    assert row + '<td class="wrap">First half</td>' in page
    assert "<summary>Edit components</summary>" in page

    page = client.get(f"/videos/{part}").text
    assert f'<li>Component of <a href="/videos/{whole}">v{whole} Whole</a></li>' in page
    assert "<li>File" not in page

    page = client.get(f"/videos/{alone}").text  # Its only reference is its file, listed above.
    assert "Referenced by" not in page
    assert "<h2>Components</h2>" not in page and "<summary>Add components</summary>" in page
