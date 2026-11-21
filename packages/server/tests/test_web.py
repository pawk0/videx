import re
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from server_helpers import API_KEY, Api, Clock, fingerprint, make_settings, technical
from videx_server.app import build_services, create_app
from videx_server.services.context import Services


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
        "/videos?source_missing=true",
        f"/videos/{video}",
        "/files",
        "/files?view=needs_upgrade",
        "/files?view=unidentified",
        f"/files/{file_id}",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
    assert "Clip &lt;b&gt;" in client.get(f"/videos/{video}").text
    assert "watermark" in client.get("/files?view=needs_upgrade").text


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
