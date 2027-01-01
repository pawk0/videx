"""Going through a list one by one, in a saved queue (docs/DESIGN.md "Catalog views")."""

import html
import re
import uuid

import pytest
from fastapi.testclient import TestClient

from server_helpers import Api, fingerprint, start_queue, technical
from test_web import sign_in
from videx_server.db.models import ReviewQueue
from videx_server.services import queues
from videx_server.services.context import Services


def add_video(api: Api, name: str, *files: tuple[str, int, int]) -> tuple[int, list[int]]:
    """A video with a file per (assessment, bitrate, video stream size)."""
    video: int = api.mutate("POST", "/videos", name=name)["video_id"]
    ids = [
        api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(uuid.uuid4().hex * 2, 1000 + n),
            technical={**technical(), "bitrate_bps": bitrate, "video_stream_bytes": stream},
            filenames=[f"{name} {n}.mkv"],
            video_id=video,
            assessment=assessment,
        )["file_id"]
        for n, (assessment, bitrate, stream) in enumerate(files)
    ]
    return video, ids


def link(page: str, label: str) -> str:
    found = re.search(rf'<a href="([^"]+)">(?:. )?{label}', page)
    assert found, page
    return html.unescape(found.group(1))


def assess(client: TestClient, api: Api, page: str, file_id: int, assessment: str) -> str:
    """Set a file's assessment with the forms of ``page``, and the address it comes back to."""
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page)
    back = re.search(r'/assessment".*?name="back" value="([^"]+)"', page, re.DOTALL)
    assert csrf and back, page
    response = client.post(
        f"/files/{file_id}/assessment",
        data={
            "csrf_token": csrf.group(1),
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(file_id)["revision"]),
            "assessment": assessment,
            "back": html.unescape(back.group(1)),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    location: str = response.headers["location"]
    return location


def test_position_steps_over_items_that_are_done() -> None:
    items = [5, 3, 9, 1]
    assert queues.position(items, {5, 9, 1}, 9) == queues.QueuePosition(3, 4, 3, True, 5, 1)
    # A done item keeps its place and counts in the total; numbers waiting elsewhere do not.
    assert queues.position(items, {5, 9, 7}, 3) == queues.QueuePosition(2, 4, 2, False, 5, 9)
    assert queues.position(items, {5}, 5) == queues.QueuePosition(1, 4, 1, True, None, None)
    assert queues.position(items, set(), 1) == queues.QueuePosition(4, 4, 0, False, None, None)
    # An item outside the queue: on to its first one.
    assert queues.position(items, {3, 1}, 7) == queues.QueuePosition(None, 4, 2, False, None, 3)


@pytest.mark.parametrize("sort", ["same_stream", "gap", "unreviewed", "unreviewed_size"])
def test_decisions_do_not_move_a_video_in_the_compare_queue(
    client: TestClient, api: Api, sort: str
) -> None:
    """Rejecting a file changes every one of these values. The first two videos lead by each of
    them, and reach the last one's or fall behind it once a file is rejected."""
    new = "unreviewed"
    last, _ = add_video(api, "Last", (new, 1_000_000, 1), (new, 900_000, 2))
    second, second_files = add_video(
        api, "Second", (new, 1_000_000, 5), (new, 300_000, 5), (new, 900_000, 7)
    )
    first, first_files = add_video(
        api, "First", (new, 1_000_000, 6), (new, 200_000, 6), (new, 990_000, 7)
    )
    sign_in(client)
    opened = start_queue(client, f"/videos?files=to_compare&sort={sort}&dir=desc")
    order = [first, second, last]
    assert opened == f"/videos/{first}?queue=1"

    page = client.get(assess(client, api, client.get(opened).text, first_files[1], "rejected")).text
    assert link(page, "Skip") == f"/videos/{second}?queue=1"
    page = client.get(link(page, "Skip")).text
    page = client.get(assess(client, api, page, second_files[1], "rejected")).text
    # On to the video that followed in the list, not back to the first; then the list ends.
    assert link(page, "Skip") == f"/videos/{last}?queue=1"
    page = client.get(link(page, "Skip")).text
    assert "End of the list" in page and "Videos to compare · 3 of 3 · 3 left" in page
    # Back the way we came.
    for video in reversed(order[:-1]):
        assert link(page, "Prev") == f"/videos/{video}?queue=1"
        page = client.get(link(page, "Prev")).text
    assert "Prev</a>" not in page

    # Finishing the first moves on to the second, in the same place as ever.
    back = assess(client, api, page, first_files[0], "rejected")
    moved = client.get(back, follow_redirects=False)
    assert moved.headers["location"] == f"/videos/{second}?queue=1&done={first}"
    # The place counts the finished video, which keeps its own.
    assert "Videos to compare · 2 of 3 · 2 left" in client.get(back).text
    assert "Videos to compare · 1 of 3 · 2 left" in client.get(f"/videos/{first}?queue=1").text


def test_decisions_do_not_move_a_file_in_the_unidentified_queue(
    client: TestClient, api: Api
) -> None:
    video = api.mutate("POST", "/videos", name="Target")["video_id"]
    a, b, c = (api.mutate("POST", "/files", filenames=[f"{x}.mkv"])["file_id"] for x in "abc")
    csrf = sign_in(client)
    opened = start_queue(client, "/files?video=unidentified&sort=assessment", b)
    # "Kept" sorts before "unreviewed", but the file after b is still c.
    page = client.get(assess(client, api, client.get(opened).text, b, "kept")).text
    assert "Unidentified · 2 of 3 · 3 left" in page  # Kept, but still without a video.
    assert link(page, "Skip") == f"/files/{c}?queue=1"
    assert link(page, "Prev") == f"/files/{a}?queue=1"
    response = client.post(
        f"/files/{b}/assign",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(b)["revision"]),
            "video_id": str(video),
            "queue": "1",
        },
        follow_redirects=False,
    )
    assert response.headers["location"] == f"/files/{c}?queue=1&done={b}"


def test_a_queue_keeps_the_items_it_was_started_with(client: TestClient, api: Api) -> None:
    _, b, c = (api.mutate("POST", "/files", filenames=[f"{x}.mkv"])["file_id"] for x in "abc")
    sign_in(client)
    opened = start_queue(client, "/files?video=unidentified")
    api.mutate("POST", "/files", filenames=["later.mkv"])
    api.mutate("DELETE", f"/files/{b}", expected_revision=1)
    page = client.get(opened).text
    # The file added since is not in it; the deleted one is no longer left.
    assert "Unidentified · 1 of 3 · 2 left" in page
    assert link(page, "Skip") == f"/files/{c}?queue=1"
    assert "End of the list" in client.get(f"/files/{c}?queue=1").text
    # Started again, the list is as it is now.
    page = client.get(start_queue(client, "/files?video=unidentified")).text
    assert "Unidentified · 1 of 3 · 3 left" in page


def test_a_queue_has_an_address_of_its_own(client: TestClient, api: Api) -> None:
    a, b = (api.mutate("POST", "/files", filenames=[f"{x}.mkv"])["file_id"] for x in "ab")
    assert client.get("/queues/1", follow_redirects=False).headers["location"] == "/sign-in"
    sign_in(client)
    assert client.get("/queues/1").status_code == 404
    list_url = "/files?video=unidentified&sort=filename"
    start_queue(client, list_url)

    def target() -> str:
        return client.get("/queues/1", follow_redirects=False).headers["location"]

    # The end of the list offers the way back to what was skipped.
    assert target() == f"/files/{a}?queue=1"
    end = client.get(f"/files/{b}?queue=1").text
    assert link(end, "Back to the first one left") == "/queues/1"
    api.mutate("POST", f"/files/{a}/assessment", expected_revision=1, assessment="rejected")
    assert target() == f"/files/{b}?queue=1"
    assert "Back to the first one left" not in client.get(f"/files/{b}?queue=1").text
    api.mutate("POST", f"/files/{b}/assessment", expected_revision=1, assessment="rejected")
    assert target() == list_url


def test_starting_a_queue_checks_its_form(client: TestClient, api: Api) -> None:
    csrf = sign_in(client)

    def start(**data: str) -> tuple[int, str | None]:
        response = client.post("/queues", data=data, follow_redirects=False)
        return response.status_code, response.headers.get("location")

    assert start(kind="unidentified")[0] == 403
    assert start(csrf_token=csrf, kind="other")[0] == 422
    # Nothing left to go through: back to the list.
    assert start(csrf_token=csrf, kind="unidentified", start="1") == (
        303,
        "/files?video=unidentified",
    )
    assert start(csrf_token=csrf, kind="compare") == (303, "/videos?files=to_compare")
    # A file that is not in the list: its first one instead.
    file_id = api.mutate("POST", "/files", filenames=["a.mkv"])["file_id"]
    assert start(csrf_token=csrf, kind="unidentified", start="99") == (
        303,
        f"/files/{file_id}?queue=1",
    )


def test_pages_open_without_a_queue_that_is_gone(client: TestClient, api: Api) -> None:
    file_id = api.mutate("POST", "/files", filenames=["a.mkv"])["file_id"]
    video, _ = add_video(api, "V", ("kept", 2, 1), ("unreviewed", 1, 2))
    sign_in(client)
    start_queue(client, "/files?video=unidentified")
    # Gone, not a number, too large for the database, and of the other kind.
    for number in ("7", "unidentified", str(2**70)):
        page = client.get(f"/files/{file_id}?queue={number}")
        assert page.status_code == 200 and 'class="queue' not in page.text
    page = client.get(f"/videos/{video}?queue=1", follow_redirects=False)
    assert page.status_code == 200 and 'class="queue' not in page.text
    # A decision made in it still comes back to the video.
    after = client.get(f"/videos/{video}/decided?queue=1", follow_redirects=False)
    assert after.headers["location"] == f"/videos/{video}"


def test_only_the_latest_queues_are_kept(
    client: TestClient, api: Api, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queues, "MAX_QUEUES", 2)
    api.mutate("POST", "/files", filenames=["a.mkv"])
    sign_in(client)
    for _ in range(3):
        start_queue(client, "/files?video=unidentified")
    with services.database.read() as session:
        assert [queue.id for queue in session.query(ReviewQueue)] == [2, 3]
