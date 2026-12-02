"""Collector core against the real server application (in-process, no network)."""

import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from server_helpers import API_KEY, Clock, make_settings
from videx_collector import collecting
from videx_collector.batch import BatchProgress, Collected, CollectJob, collect_batch
from videx_collector.cache import HashCache
from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.collecting import collect_one, resolve_review
from videx_collector.inspection import Inspection
from videx_collector.lifecycle import SavedFile
from videx_collector.renaming import RenameItem, preview_item, report_pending, run_batch
from videx_collector.trashing import find_rejected, move_to_trash
from videx_contracts.api.commands import AssessmentSet, VideoCreate
from videx_contracts.api.previews import CollectionOrigin, Resolution
from videx_contracts.common import OriginInput, PrimaryVideo, TechnicalMetadata
from videx_contracts.wire import to_wire
from videx_server.app import build_services, create_app


@pytest.fixture
def server(tmp_path: Path) -> Iterator[TestClient]:
    services = build_services(make_settings(tmp_path / "catalog.sqlite3"))
    services.clock = Clock()
    yield TestClient(create_app(services))
    services.database.dispose()


@pytest.fixture
def client(server: TestClient) -> VidexClient:
    return VidexClient("http://testserver", API_KEY, http=FlakyReports(server).client())


def fake_inspection(codec: str = "hevc") -> Inspection:
    return Inspection(
        TechnicalMetadata(
            duration_us=60_000_000,
            container="matroska",
            primary_video=PrimaryVideo(
                video_codec=codec, width=1920, height=1080, scan_type="progressive"
            ),
            bitrate_bps=None,
        )
    )


@pytest.fixture
def inspected(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    codecs = ["hevc"]

    def fake_inspect(path: Path, ffprobe: str | None = None) -> Inspection:
        del path, ffprobe
        return fake_inspection(codecs[0])

    monkeypatch.setattr(collecting, "inspect", fake_inspect)
    return codecs


def post(server: TestClient, path: str, body: object) -> dict[str, object]:
    response = server.post(
        f"/api/v1{path}", json=body, headers={"Authorization": f"Bearer {API_KEY}"}
    )
    assert response.status_code == 200, response.text
    result: dict[str, object] = response.json()["result"]
    return result


def test_collect_review_rename_restore(
    tmp_path: Path, server: TestClient, client: VidexClient, inspected: list[str]
) -> None:
    path = tmp_path / "My Show.mkv"
    path.write_bytes(b"\x00" * 4096)

    first = collect_one(client, path)
    assert first.state == "saved" and first.result is not None and first.result.created
    file_id = first.result.file_id

    # Conflicting metadata on a second encounter requires review; nothing saved meanwhile.
    inspected[0] = "h264"
    second = collect_one(client, path)
    assert second.state == "review"
    assert [c.key for c in second.conflicts] == ["/technical/primary_video"]
    resolve_review(client, second, [Resolution(key="/technical/primary_video", choice="current")])
    assert second.state == "saved", second.message

    # Assign and keep, then rename through check → rename → report.
    video_id = post(
        server, "/videos", to_wire(VideoCreate(operation_id=str(uuid.uuid4()), name="My Show"))
    )["video_id"]
    detail = client.file(file_id)
    server.patch(
        f"/api/v1/files/{file_id}",
        json={
            "operation_id": str(uuid.uuid4()),
            "expected_revision": detail.revision,
            "video_id": video_id,
        },
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    revision = client.file(file_id).revision
    post(
        server,
        f"/files/{file_id}/assessment",
        to_wire(
            AssessmentSet(
                operation_id=str(uuid.uuid4()), expected_revision=revision, assessment="kept"
            )
        ),
    )
    assert second.hashed is not None
    item = RenameItem(path, file_id, second.hashed)
    preview_item(client, item)
    assert item.state == "ready", item.message
    run_batch(client, [item])
    assert item.state == "reported", item.message
    new_path = (
        tmp_path
        / f"My Show [1080p][x265][vx-v{video_id}-{second.hashed.fingerprint.full_hash[:8]}].mkv"
    )
    assert new_path.exists() and not path.exists()
    assert set(client.file(file_id).filenames) == {"My Show.mkv", new_path.name}

    # Restore the previous name from rename history.
    restore = RenameItem(new_path, file_id, second.hashed, "restore", "My Show.mkv")
    preview_item(client, restore)
    run_batch(client, [restore])
    assert restore.state == "reported", restore.message
    assert path.exists()
    assert "My Show.mkv" in client.restorable_filenames(file_id)


def test_existing_destination_is_skipped(
    tmp_path: Path, server: TestClient, client: VidexClient, inspected: list[str]
) -> None:
    del inspected
    path = tmp_path / "Clip.mkv"
    path.write_bytes(b"\x01" * 100)
    saved = collect_one(client, path)
    assert saved.result is not None and saved.hashed is not None
    video = post(server, "/videos", {"operation_id": str(uuid.uuid4()), "name": "C"})["video_id"]
    server.patch(
        f"/api/v1/files/{saved.result.file_id}",
        json={"operation_id": str(uuid.uuid4()), "expected_revision": 1, "video_id": video},
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    post(
        server,
        f"/files/{saved.result.file_id}/assessment",
        {"operation_id": str(uuid.uuid4()), "expected_revision": 2, "assessment": "kept"},
    )
    item = RenameItem(path, saved.result.file_id, saved.hashed)
    preview_item(client, item)
    assert item.new_filename is not None
    (tmp_path / item.new_filename).write_bytes(b"occupied")
    run_batch(client, [item])
    assert item.state == "skipped"
    assert path.exists()
    assert (tmp_path / item.new_filename).read_bytes() == b"occupied"


def test_report_failure_keeps_pending_report(
    tmp_path: Path, server: TestClient, inspected: list[str]
) -> None:
    del inspected
    flaky = FlakyReports(server)
    client = VidexClient("http://testserver", API_KEY, http=flaky.client())
    path = tmp_path / "A.mkv"
    path.write_bytes(b"\x02" * 100)
    saved = collect_one(client, path)
    assert saved.result is not None and saved.hashed is not None
    video = post(server, "/videos", {"operation_id": str(uuid.uuid4()), "name": "A"})["video_id"]
    server.patch(
        f"/api/v1/files/{saved.result.file_id}",
        json={"operation_id": str(uuid.uuid4()), "expected_revision": 1, "video_id": video},
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    post(
        server,
        f"/files/{saved.result.file_id}/assessment",
        {"operation_id": str(uuid.uuid4()), "expected_revision": 2, "assessment": "kept"},
    )

    other = tmp_path / "B.mkv"
    other.write_bytes(b"\x03" * 100)
    item = RenameItem(path, saved.result.file_id, saved.hashed)
    preview_item(client, item)
    flaky.fail_reports = True
    run_batch(client, [item])
    assert item.state == "pending_report"
    assert item.renamed_to is not None and item.renamed_to.exists()
    pending = item.pending
    flaky.fail_reports = False
    report_pending(client, item)
    assert item.state == "reported"
    # The lost first response was committed: the retry replayed the same event.
    events = server.get(
        f"/api/v1/files/{saved.result.file_id}/rename-events",
        headers={"Authorization": f"Bearer {API_KEY}"},
    ).json()["items"]
    assert len(events) == 1 and pending is not None and events[0]["event_id"] == pending.event_id


class FlakyReports:
    """Delivers rename reports to the server but loses the response while enabled."""

    def __init__(self, inner: TestClient) -> None:
        self.inner = inner
        self.fail_reports = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.request(
            request.method, str(request.url), content=request.read(), headers=dict(request.headers)
        )
        if self.fail_reports and request.url.path.endswith("/rename-reports"):
            raise httpx.ReadTimeout("lost response", request=request)
        return httpx.Response(
            response.status_code, headers=response.headers, content=response.content
        )

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))


def test_uncertain_outcome_is_raised_on_transport_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client = VidexClient(
        "http://x", API_KEY, http=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(UncertainOutcome):
        client.server_info()


def test_error_envelopes_become_api_errors(client: VidexClient) -> None:
    with pytest.raises(ApiError) as caught:
        client.file(999)
    assert (caught.value.status, caught.value.code) == (404, "not_found")
    assert caught.value.details == {"resource_kind": "file", "id": 999}
    assert caught.value.retryable is False


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (409, b"not json", ApiError),
        (409, b'{"error": {"code": "x"}}', ApiError),  # Not a complete envelope.
        (502, b"<html>Bad gateway</html>", UncertainOutcome),
    ],
)
def test_responses_without_an_envelope_fall_back(
    status: int, body: bytes, expected: type[Exception]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=body)

    client = VidexClient(
        "http://x", API_KEY, http=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(expected) as caught:
        client.server_info()
    if isinstance(caught.value, ApiError):
        assert caught.value.code == "http_error"


def test_collect_attaches_confirmed_origin(
    tmp_path: Path, client: VidexClient, inspected: list[str]
) -> None:
    del inspected
    path = tmp_path / "Release.mkv"
    path.write_bytes(b"\x01" * 4096)
    origin = CollectionOrigin(
        origin=OriginInput(kind="url", value="https://example.com/release", label="Release page"),
        associate_filename=True,
    )
    item = collect_one(client, path, origins=[origin])
    assert item.state == "saved" and item.result is not None, item.message
    [saved] = client.file(item.result.file_id).origins
    assert (saved.kind, saved.value, saved.label) == (
        "url",
        "https://example.com/release",
        "Release page",
    )
    assert saved.filenames == ["Release.mkv"]


def test_cancelled_collection_leaves_the_file_queued(
    tmp_path: Path, client: VidexClient, inspected: list[str]
) -> None:
    path = tmp_path / "Cancelled.mkv"
    path.write_bytes(b"\x00" * 4096)
    item = collect_one(client, path, cancelled=lambda: True)
    assert item.state == "queued" and item.result is None and item.command is None
    assert "Cancelled" in item.message


def test_trash_only_rejected_and_unchanged_files(
    tmp_path: Path, server: TestClient, client: VidexClient, inspected: list[str]
) -> None:
    del inspected
    items: list[SavedFile] = []
    for n, name in enumerate(["Rejected.mkv", "Kept.mkv", "Changed.mkv"]):
        path = tmp_path / name
        path.write_bytes(bytes([n]) * 4096)
        collected = collect_one(client, path)
        assert collected.result is not None and collected.hashed is not None
        items.append(SavedFile(path, collected.result.file_id, collected.hashed))
        assessment = "kept" if name == "Kept.mkv" else "rejected"
        post(
            server,
            f"/files/{collected.result.file_id}/assessment",
            to_wire(
                AssessmentSet(
                    operation_id=str(uuid.uuid4()), expected_revision=1, assessment=assessment
                )
            ),
        )

    check = find_rejected(client, items)
    assert [i.path.name for i in check.rejected] == ["Rejected.mkv", "Changed.mkv"]
    assert check.not_rejected == 1 and not check.errors

    trashed: list[Path] = []

    def trash(path: Path) -> bool:
        trashed.append(path)
        return True

    (tmp_path / "Changed.mkv").write_bytes(b"\xff" * 10)
    rejected, changed = check.rejected
    assert move_to_trash(rejected, trash) is None
    assert move_to_trash(changed, trash) is not None
    assert trashed == [tmp_path / "Rejected.mkv"]
    # The catalog keeps the record.
    assert client.file(rejected.file_id).assessment == "rejected"


def make_old(path: Path, content: bytes) -> int:
    """Write ``content`` with a modification time an hour ago; returns that time."""
    path.write_bytes(content)
    past = time.time_ns() - 3600 * 1_000_000_000
    os.utime(path, ns=(past, past))
    return past


def test_cached_file_is_not_read_again(
    tmp_path: Path, client: VidexClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_inspect(path: Path, ffprobe: str | None = None) -> Inspection:
        del ffprobe
        calls.append(path.name)
        return fake_inspection()

    monkeypatch.setattr(collecting, "inspect", fake_inspect)
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = tmp_path / "Movie.mkv"
    _ = make_old(path, b"\x01" * 4096)

    first = collect_one(client, path, cache=cache)
    assert first.state == "saved" and not first.from_cache and calls == ["Movie.mkv"]
    assert first.result is not None and first.hashed is not None

    def no_hashing(*args: object, **kwargs: object) -> object:
        raise AssertionError("an unchanged file was read again")

    monkeypatch.setattr(collecting, "hash_file", no_hashing)
    renamed = path.rename(tmp_path / "Movie (renamed).mkv")
    second = collect_one(client, renamed, cache=cache)
    assert second.state == "saved" and second.from_cache, second.message
    assert second.result is not None and second.result.file_id == first.result.file_id
    assert not second.result.created and "not read again" in second.message
    assert second.hashed is not None
    assert second.hashed.fingerprint == first.hashed.fingerprint
    assert second.inspection == fake_inspection() and calls == ["Movie.mkv"]
    # The encounter under the new name is still recorded in the catalog.
    assert "Movie (renamed).mkv" in client.file(first.result.file_id).filenames


def test_verify_rereads_and_reports_a_silent_change(
    tmp_path: Path, client: VidexClient, inspected: list[str]
) -> None:
    del inspected
    cache = HashCache(tmp_path / "cache.sqlite3")
    path = tmp_path / "Movie.mkv"
    mtime = make_old(path, b"\x01" * 4096)
    first = collect_one(client, path, cache=cache)
    assert first.result is not None

    # Same size and modification time, different bytes: only a full read can tell.
    path.write_bytes(b"\x02" * 4096)
    os.utime(path, ns=(mtime, mtime))
    trusted = collect_one(client, path, cache=cache)
    assert trusted.from_cache and trusted.result is not None
    assert trusted.result.file_id == first.result.file_id

    verified = collect_one(client, path, cache=cache, verify=True)
    assert not verified.from_cache and verified.result is not None
    assert verified.result.created and verified.result.file_id != first.result.file_id
    assert any("content differs" in w for w in verified.warnings)
    # The cache now holds the corrected fingerprint.
    again = collect_one(client, path, cache=cache)
    assert again.from_cache and again.result is not None
    assert again.result.file_id == verified.result.file_id


def test_batch_progress_counts_only_files_read(
    tmp_path: Path, client: VidexClient, inspected: list[str]
) -> None:
    del inspected
    cache = HashCache(tmp_path / "cache.sqlite3")
    known, new = tmp_path / "Known.mkv", tmp_path / "New.mkv"
    _ = make_old(known, b"\x01" * 4096)
    assert collect_one(client, known, cache=cache).state == "saved"
    _ = make_old(new, b"\x02" * 8192)
    job = CollectJob([known, new], [4096, 8192], None, [], cache)
    assert job.bytes_to_read() == [0, 8192]
    events: list[object] = []
    collect_batch(client, job, events.append, lambda: False)
    totals = {e.total for e in events if isinstance(e, BatchProgress)}
    assert totals == {8192}
    items = [e.item for e in events if isinstance(e, Collected)]
    assert [i.from_cache for i in items] == [True, False]
    assert job.bytes_to_read() == [0, 0]
    verify = CollectJob([known, new], [4096, 8192], None, [], cache, verify=True)
    assert verify.bytes_to_read() == [4096, 8192]
