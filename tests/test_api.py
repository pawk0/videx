"""The collector's JSON API, as the collector calls it."""

from fastapi.testclient import TestClient

from conftest import item
from videx.server.context import Videx


def test_every_route_needs_the_key(app: Videx) -> None:
    anonymous = TestClient(app)
    assert anonymous.get("/api/info").status_code == 401
    wrong = {"Authorization": "Bearer " + "x" * 40}
    assert anonymous.post("/api/collect", headers=wrong, json={}).status_code == 401
    assert anonymous.get("/healthz").json() == {"status": "ok"}


def test_collect_then_look_up(api: TestClient) -> None:
    body = {"items": [item(1), item(2, width=640, height=480)], "origin": "example.org"}
    first = api.post("/api/collect", json=body).json()["items"]
    again = api.post("/api/collect", json=body).json()["items"]
    assert [(i["file_id"], i["created"]) for i in first] == [(1, True), (2, True)]
    assert [(i["file_id"], i["created"]) for i in again] == [(1, False), (2, False)]
    files = api.get("/api/files", params={"id": [2, 1, 99]}).json()["items"]
    assert [(f["id"], f["filenames"], f["video_id"]) for f in files] == [
        (1, ["file 1.mkv"], None),
        (2, ["file 2.mkv"], None),
    ]


def test_bad_requests_are_refused(api: TestClient) -> None:
    too_many = {"items": [item(n) for n in range(101)]}
    assert api.post("/api/collect", json=too_many).status_code == 422
    assert api.post("/api/collect", json={"items": [item(1, width=640)]}).status_code == 422
    assert api.post("/api/collect", json={"items": [item(1, "a/b.mkv")]}).status_code == 422
    assert api.post("/api/collect", json={"items": [], "extra": 1}).status_code == 422
    assert api.get("/api/files", params={"id": list(range(101))}).status_code == 422


def test_rename_plan_and_report(api: TestClient) -> None:
    collected = item(1, "Movie.mkv", video_codec="h264", width=1920, height=1080)
    api.post("/api/collect", json={"items": [collected]})
    request = {"fingerprint": collected["fingerprint"], "filename": "Movie.mkv"}
    plan = api.post("/api/rename-plan", json=request).json()["plan"]
    assert plan == {"kind": "blocked", "reasons": ["Assign the file to a video first."]}
    unknown = {"fingerprint": item(2)["fingerprint"], "filename": "x.mkv"}
    assert api.post("/api/rename-plan", json=unknown).json()["plan"]["kind"] == "blocked"

    report = {
        "event_id": "12345678-1234-1234-1234-123456789012",
        "fingerprint": collected["fingerprint"],
        "previous_filename": "Movie.mkv",
        "new_filename": "Movie [1080p].mkv",
        "completed_at": "2026-01-01T00:00:00Z",
    }
    assert api.post("/api/renames", json=report).status_code == 204
    assert api.post("/api/renames", json=report).status_code == 204  # A resend is harmless.
    (info,) = api.get("/api/files", params={"id": 1}).json()["items"]
    assert (info["filenames"], info["restorable"]) == (
        ["Movie [1080p].mkv", "Movie.mkv"],
        ["Movie.mkv"],
    )
    missing = {**report, "fingerprint": item(3)["fingerprint"]}
    assert api.post("/api/renames", json=missing).status_code == 404
