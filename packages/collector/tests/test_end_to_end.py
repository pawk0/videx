"""Collector core against the real server application (in-process, no network)."""

import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from server_helpers import API_KEY, Clock, new_services
from videx_collector import cache as cache_module
from videx_collector import collecting
from videx_collector.batch import (
    BatchProgress,
    Collected,
    CollectJob,
    RefreshTarget,
    collect_batch,
    refresh,
    retry,
)
from videx_collector.cache import HashCache
from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.collecting import collect_one, resolve_review
from videx_collector.detection.read import Fragments, Gaps, Timeline
from videx_collector.hashing import HashResult, LocalSnapshot
from videx_collector.inspection import Inspection, InspectionError
from videx_collector.lifecycle import SavedFile
from videx_collector.renaming import (
    RenameItem,
    preview_item,
    preview_items,
    report_pending,
    run_batch,
)
from videx_collector.trashing import find_rejected, trash_all
from videx_contracts.api.commands import AssessmentSet, VideoCreate
from videx_contracts.api.previews import CollectionOrigin, CollectionSave, Resolution
from videx_contracts.common import (
    MAX_BATCH_ITEMS,
    Fingerprint,
    OriginInput,
    PrimaryVideo,
    TechnicalMetadata,
)
from videx_contracts.detections import READ_CHECKS_VERSION
from videx_contracts.wire import to_wire
from videx_server.api.v1 import routes
from videx_server.app import create_app


@pytest.fixture
def server(tmp_path: Path) -> Iterator[TestClient]:
    services = new_services(tmp_path / "catalog.sqlite3")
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
        ),
        detections=(),  # The probe checks finished and found nothing.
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


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (httpx.ConnectError("down"), "No response from the server."),
        (httpx.ReadTimeout("slow"), "No response from the server in time."),
    ],
)
def test_uncertain_outcome_is_raised_on_transport_failure(
    error: httpx.HTTPError, message: str
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise error

    client = VidexClient(
        "http://x", API_KEY, http=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(UncertainOutcome) as caught:
        client.server_info()
    assert str(caught.value) == message


@pytest.mark.usefixtures("inspected")
def test_a_failed_identification_is_mentioned_once(tmp_path: Path, server: TestClient) -> None:
    recorder = Recorder(server)
    client = recorder.client()
    path = tmp_path / "Movie.mkv"
    path.write_bytes(b"\x01" * 4096)
    # The save fails for the same reason, which its message gives.
    recorder.lose = {"/identification-batches", "/collection-batches"}
    both = collect_one(client, path)
    assert both.state == "uncertain"
    assert not any("Identification" in w for w in both.warnings)
    assert both.message == (
        "The save is not confirmed; retry it. (No response from the server in time.)"
    )
    # A save that went through says nothing of it, so a warning does.
    recorder.lose = {"/identification-batches"}
    saved = collect_one(client, path)
    assert saved.state == "saved"
    assert saved.warnings[-1] == (
        "Identification unavailable: No response from the server in time."
    )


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
    def handler(_request: httpx.Request) -> httpx.Response:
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
    del inspected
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

    checked: list[object] = []
    check = find_rejected(client, items, emit=checked.append)
    assert checked == [3]  # One request for all of them.
    assert [i.path.name for i in check.rejected] == ["Rejected.mkv", "Changed.mkv"]
    assert check.not_rejected == 1 and not check.errors

    trashed: list[Path] = []

    def trash(path: Path) -> bool:
        trashed.append(path)
        return True

    (tmp_path / "Changed.mkv").write_bytes(b"\xff" * 10)
    rejected, _changed = check.rejected
    handled: list[object] = []
    result = trash_all(check.rejected, trash, handled.append)
    assert handled == [1, 2]
    assert result.moved == {tmp_path / "Rejected.mkv"}
    assert [p.split(":")[0] for p in result.problems] == ["Changed.mkv"]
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

    def no_hashing(*_args: object, **_kwargs: object) -> object:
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


def test_a_known_file_inspected_again_says_so(
    tmp_path: Path, client: VidexClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*_args: object) -> Inspection:
        raise InspectionError("ffprobe was not found")

    def working(*_args: object) -> Inspection:
        return fake_inspection()

    cache = HashCache(tmp_path / "cache.sqlite3")
    path = tmp_path / "Movie.mkv"
    _ = make_old(path, b"\x01" * 4096)
    monkeypatch.setattr(collecting, "inspect", failing)
    first = collect_one(client, path, cache=cache)
    assert first.message == "Added to the catalog" and not first.inspected_again
    # Another failed inspection adds nothing; its warning says so.
    failed = collect_one(client, path, cache=cache)
    assert failed.message == "Already in the catalog (unchanged; not read again)"
    assert any("Inspection failed" in w for w in failed.warnings)

    monkeypatch.setattr(collecting, "inspect", working)
    again = collect_one(client, path, cache=cache)
    assert again.from_cache and again.inspected_again
    assert again.message == (
        "Already in the catalog (unchanged; inspected again, not read in full)"
    )
    # Its inspection is remembered, so the next collection needs none.
    known = collect_one(client, path, cache=cache)
    assert known.message == "Already in the catalog (unchanged; not read again)"
    # A full read inspects the file too, but is not marked.
    verified = collect_one(client, path, cache=cache, verify=True)
    assert verified.message == "Already in the catalog" and not verified.inspected_again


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
    # "Read again" reads only the files it names, though the cache knows both.
    again = CollectJob([known, new], [4096, 8192], None, [], cache, read_again=frozenset({0}))
    assert again.bytes_to_read() == [4096, 0]
    events.clear()
    collect_batch(client, again, events.append, lambda: False)
    items = [e.item for e in events if isinstance(e, Collected)]
    assert [i.from_cache for i in items] == [False, True]
    assert {e.total for e in events if isinstance(e, BatchProgress)} == {4096}


def test_batch_reads_only_files_with_outdated_checks(
    tmp_path: Path, client: VidexClient, inspected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    del inspected

    def scanned(*_args: object) -> Timeline:
        return Timeline(Gaps(), Fragments())

    monkeypatch.setattr(collecting, "scan_timeline", scanned)
    cache = HashCache(tmp_path / "cache.sqlite3")
    outdated, current = tmp_path / "Outdated.mkv", tmp_path / "Current.mkv"
    _ = make_old(outdated, b"\x01" * 4096)
    _ = make_old(current, b"\x02" * 8192)
    with monkeypatch.context() as older:  # Collected by a collector with older checks.
        older.setattr(cache_module, "READ_CHECKS_VERSION", READ_CHECKS_VERSION - 1)
        assert collect_one(client, outdated, cache=cache).state == "saved"
    assert collect_one(client, current, cache=cache).state == "saved"
    paths, sizes = [outdated, current], [4096, 8192]
    assert CollectJob(paths, sizes, None, [], cache).bytes_to_read() == [0, 0]
    job = CollectJob(paths, sizes, None, [], cache, read_outdated=True)
    assert job.bytes_to_read() == [4096, 0]
    events: list[object] = []
    collect_batch(client, job, events.append, lambda: False)
    items = [e.item for e in events if isinstance(e, Collected)]
    assert [i.from_cache for i in items] == [False, True]
    assert not any(i.needs_read for i in items)
    assert {e.total for e in events if isinstance(e, BatchProgress)} == {4096}
    assert job.bytes_to_read() == [0, 0]  # Read under the current version now.


# ---------------------------------------------------------------- batched server requests


class Recorder:
    """Passes requests to the server, recording their paths; can lose the response to a
    route."""

    def __init__(self, inner: TestClient) -> None:
        self.inner = inner
        self.paths: list[str] = []
        self.lose: set[str] = set()

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        self.paths.append(path)
        response = self.inner.request(
            request.method, str(request.url), content=request.read(), headers=dict(request.headers)
        )
        if path in self.lose:
            raise httpx.ReadTimeout("lost response", request=request)
        return httpx.Response(
            response.status_code, headers=response.headers, content=response.content
        )

    def client(self) -> VidexClient:
        http = httpx.Client(transport=httpx.MockTransport(self.handle))
        return VidexClient("http://testserver", API_KEY, http=http)


def run_job(client: VidexClient, job: CollectJob) -> list[Collected]:
    events: list[object] = []
    collect_batch(client, job, events.append, lambda: False)
    return [e for e in events if isinstance(e, Collected)]


def test_batch_sends_prepared_files_together(
    tmp_path: Path, server: TestClient, inspected: list[str]
) -> None:
    del inspected
    recorder = Recorder(server)
    client = recorder.client()
    cache = HashCache(tmp_path / "cache.sqlite3")
    names = ["A.mkv", "B.mkv", "New.mkv", "C.mkv"]
    paths = [tmp_path / name for name in names]
    for number, path in enumerate(paths):
        _ = make_old(path, bytes([number + 1]) * 4096)
    for path in (paths[0], paths[1], paths[3]):
        assert collect_one(client, path, cache=cache).state == "saved"
    recorder.paths.clear()

    collected = run_job(client, CollectJob(paths, [4096] * 4, None, [], cache))
    # The two cached files go before New.mkv is read; New.mkv and C.mkv go together at the end.
    assert recorder.paths == [
        "/identification-batches",
        "/collection-batches",
        "/identification-batches",
        "/collection-batches",
    ]
    assert [c.index for c in collected] == [0, 1, 2, 3]
    items = [c.item for c in collected]
    assert [i.state for i in items] == ["saved"] * 4
    assert [i.from_cache for i in items] == [True, True, False, True]
    assert all(i.identification is not None for i in items)
    assert items[2].result is not None and items[2].result.created
    assert len({i.command.operation_id for i in items if i.command is not None}) == 4


def test_batch_items_keep_their_own_outcome(
    tmp_path: Path, client: VidexClient, inspected: list[str]
) -> None:
    first, second = tmp_path / "First.mkv", tmp_path / "Second.mkv"
    _ = make_old(first, b"\x01" * 4096)
    _ = make_old(second, b"\x02" * 4096)
    assert collect_one(client, first).state == "saved"
    inspected[0] = "h264"  # First.mkv now disagrees with the catalog's codec.
    collected = run_job(client, CollectJob([first, second], [4096, 4096], None, []))
    review, saved = (c.item for c in collected)
    assert review.state == "review" and review.conflicts[0].key == "/technical/primary_video"
    assert saved.state == "saved" and saved.result is not None and saved.result.created


def test_lost_batch_response_leaves_every_item_retryable(
    tmp_path: Path, server: TestClient, inspected: list[str]
) -> None:
    del inspected
    recorder = Recorder(server)
    client = recorder.client()
    paths = [tmp_path / "One.mkv", tmp_path / "Two.mkv"]
    for number, path in enumerate(paths):
        _ = make_old(path, bytes([number + 1]) * 4096)
    recorder.lose.add("/collection-batches")
    items = [c.item for c in run_job(client, CollectJob(paths, [4096, 4096], None, []))]
    assert [i.state for i in items] == ["uncertain", "uncertain"]

    recorder.lose.clear()
    recorder.paths.clear()
    retried = [retry(client, item.copy(), None) for item in items]
    # The saves were committed with the lost response: the same commands replay them.
    assert recorder.paths == ["/collections", "/collections"]
    assert [i.state for i in retried] == ["saved", "saved"]
    assert all(i.result is not None and i.result.created for i in retried)


def test_a_batch_route_error_is_raised_for_every_item(
    server: TestClient,
) -> None:
    def unauthorized(request: httpx.Request) -> httpx.Response:
        response = server.request(
            request.method, str(request.url), content=request.read(), headers={}
        )
        return httpx.Response(response.status_code, content=response.content)

    http = httpx.Client(transport=httpx.MockTransport(unauthorized))
    client = VidexClient("http://testserver", API_KEY, http=http)
    command = CollectionSave(
        operation_id=str(uuid.uuid4()),
        fingerprint=Fingerprint(hash_algorithm="blake3", full_hash="ab" * 32, byte_size=1),
        filename="One.mkv",
    )
    with pytest.raises(ApiError) as caught:
        client.save_collections([command])
    assert caught.value.code == "authentication_required"
    assert client.save_collections([]) == [] and client.identify_many([]) == []


def test_refresh_identifies_targets_in_one_request(
    tmp_path: Path, server: TestClient, inspected: list[str]
) -> None:
    del inspected
    recorder = Recorder(server)
    client = recorder.client()
    paths = [tmp_path / "One.mkv", tmp_path / "Two.mkv"]
    for number, path in enumerate(paths):
        _ = make_old(path, bytes([number + 1]) * 4096)
    items = [c.item for c in run_job(client, CollectJob(paths, [4096, 4096], None, []))]
    targets = []
    for item in items:
        assert item.hashed is not None
        targets.append(RefreshTarget(item, item.hashed.fingerprint, item.path.name))
    recorder.paths.clear()
    events: list[object] = []
    refreshed = refresh(client, targets, events.append, lambda: False)
    assert recorder.paths == ["/identification-batches"] and events == [1]
    assert [item for item, _ in refreshed.results] == items and refreshed.errors == []
    exact = [result.exact_match for _, result in refreshed.results]
    assert [m.id if m else None for m in exact] == [
        i.result.file_id if i.result else None for i in items
    ]

    recorder.lose.add("/identification-batches")
    lost = refresh(client, targets, events.append, lambda: False)
    assert lost.results == [] and [e.split(":")[0] for e in lost.errors] == ["One.mkv", "Two.mkv"]


def test_batches_follow_a_smaller_server_limit(
    tmp_path: Path, server: TestClient, inspected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    del inspected
    recorder = Recorder(server)
    client = recorder.client()
    assert client.batch_limit == MAX_BATCH_ITEMS
    monkeypatch.setattr(routes, "MAX_BATCH_ITEMS", 1)
    assert client.server_info().max_batch_items == 1 and client.batch_limit == 1
    paths = [tmp_path / "One.mkv", tmp_path / "Two.mkv"]
    for number, path in enumerate(paths):
        _ = make_old(path, bytes([number + 1]) * 4096)
    recorder.paths.clear()
    items = [c.item for c in run_job(client, CollectJob(paths, [4096, 4096], None, []))]
    assert recorder.paths == ["/identification-batches", "/collection-batches"] * 2
    assert [i.state for i in items] == ["saved", "saved"]

    targets = []
    for item in items:
        assert item.hashed is not None
        targets.append(RefreshTarget(item, item.hashed.fingerprint, item.path.name))
    recorder.paths.clear()
    events: list[object] = []
    _ = refresh(client, targets, events.append, lambda: False)
    assert recorder.paths == ["/identification-batches"] * 2 and events == [0, 1]

    renames = renameable(server, tmp_path, ["Three.mkv", "Four.mkv"])
    recorder.paths.clear()
    preview_items(client, renames)
    assert recorder.paths == ["/rename-preview-batches"] * 2
    assert [i.state for i in renames] == ["ready", "ready"]

    # A limit passed in, from an earlier answer, applies without asking; a larger one does not.
    assert VidexClient("http://x", API_KEY, batch_limit=3).batch_limit == 3
    assert VidexClient("http://x", API_KEY, batch_limit=1000).batch_limit == MAX_BATCH_ITEMS


# ---------------------------------------------------------------- batched rejected checks


def rejected_copies(
    client: VidexClient, server: TestClient, tmp_path: Path, names: list[str]
) -> list[SavedFile]:
    """Collected files the catalog marks as rejected, each with its local copy."""
    items: list[SavedFile] = []
    for number, name in enumerate(names):
        path = tmp_path / name
        path.write_bytes(bytes([number + 1]) * 4096)
        collected = collect_one(client, path)
        assert collected.result is not None and collected.hashed is not None
        file_id = collected.result.file_id
        command = AssessmentSet(
            operation_id=str(uuid.uuid4()), expected_revision=1, assessment="rejected"
        )
        post(server, f"/files/{file_id}/assessment", to_wire(command))
        items.append(SavedFile(path, file_id, collected.hashed))
    return items


def test_rejected_check_asks_in_batches_and_can_be_cancelled(
    tmp_path: Path, server: TestClient, inspected: list[str]
) -> None:
    del inspected
    recorder = Recorder(server)
    client = recorder.client()
    items = rejected_copies(client, server, tmp_path, ["One.mkv", "Two.mkv", "Three.mkv"])
    client.batch_limit = 2
    recorder.paths.clear()
    checked: list[object] = []
    check = find_rejected(client, items, emit=checked.append)
    assert check.rejected == items and not check.errors
    assert recorder.paths == ["/identification-batches"] * 2 and checked == [2, 3]

    # Cancelled after the first request: the rest is not asked about.
    checked.clear()
    check = find_rejected(client, items, lambda: bool(checked), checked.append)
    assert check.rejected == items[:2] and checked == [2]


def test_files_of_a_failed_rejected_check_are_not_offered(
    tmp_path: Path, server: TestClient, inspected: list[str]
) -> None:
    del inspected
    recorder = Recorder(server)
    client = recorder.client()
    items = rejected_copies(client, server, tmp_path, ["One.mkv", "Two.mkv"])
    recorder.lose.add("/identification-batches")
    check = find_rejected(client, items)
    assert check.rejected == [] and check.not_rejected == 0
    assert [e.split(":")[0] for e in check.errors] == ["One.mkv", "Two.mkv"]


def test_rejected_check_leaves_files_whose_record_is_now_another(
    tmp_path: Path, server: TestClient, client: VidexClient, inspected: list[str]
) -> None:
    del inspected
    names = ["Corrected.mkv", "Other.mkv", "Same.mkv"]
    corrected, other, same = rejected_copies(client, server, tmp_path, names)
    # The first record is still rejected, but now describes other bytes than the local copy's.
    preview = server.post(
        "/api/v1/action-previews",
        json={
            "action": "correct_fingerprint",
            "parameters": {
                "file_id": corrected.file_id,
                "fingerprint": {"hash_algorithm": "blake3", "full_hash": "f" * 64, "byte_size": 9},
                "same_bytes_confirmed": True,
            },
        },
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert preview.status_code == 200, preview.text
    token = preview.json()["preview_token"]
    post(server, "/actions", {"operation_id": str(uuid.uuid4()), "preview_token": token})
    assert client.file(corrected.file_id).assessment == "rejected"
    # The second copy was saved as a record other than the one its bytes have now.
    moved = SavedFile(other.path, same.file_id, other.hashed)

    check = find_rejected(client, [corrected, moved, same])
    assert check.rejected == [same] and check.not_rejected == 0
    assert check.errors == [
        f"Corrected.mkv: the catalog no longer has it as file #{corrected.file_id}",
        f"Other.mkv: the catalog no longer has it as file #{same.file_id}",
    ]


# ---------------------------------------------------------------- batched rename previews


def renameable(server: TestClient, tmp_path: Path, names: list[str]) -> list[RenameItem]:
    """Catalog files assigned to one video, each with a local copy to rename."""
    video_id = post(
        server, "/videos", to_wire(VideoCreate(operation_id=str(uuid.uuid4()), name="Show"))
    )["video_id"]
    items: list[RenameItem] = []
    for number, name in enumerate(names):
        fingerprint = Fingerprint(
            hash_algorithm="blake3", full_hash=f"{number + 1:02x}" * 32, byte_size=4096
        )
        file_id = post(
            server,
            "/files",
            {
                "operation_id": str(uuid.uuid4()),
                "fingerprint": to_wire(fingerprint),
                "technical": to_wire(fake_inspection().technical),
                "filenames": [name],
                "video_id": video_id,
            },
        )["file_id"]
        assert isinstance(file_id, int)
        path = tmp_path / name
        path.write_bytes(b"\x00" * 4096)
        items.append(RenameItem(path, file_id, HashResult(fingerprint, LocalSnapshot.of(path))))
    return items


def test_rename_previews_travel_together(tmp_path: Path, server: TestClient) -> None:
    recorder = Recorder(server)
    client = recorder.client()
    one, two = renameable(server, tmp_path, ["One.mkv", "Two.mkv"])
    gone = RenameItem(tmp_path / "Gone.mkv", 10_000, one.hashed)
    updated: list[RenameItem] = []
    preview_items(client, [one, gone, two], updated.append)
    assert recorder.paths == ["/rename-preview-batches"]
    assert updated == [one, gone, two]
    assert (one.state, two.state) == ("ready", "ready"), (one.message, two.message)
    assert one.new_filename is not None and one.new_filename.startswith("One [1080p][x265][vx-v")
    assert (gone.state, gone.message) == ("failed", "The file was not found.")
    run_batch(client, [one, two])
    assert (one.state, two.state) == ("reported", "reported")


def test_a_lost_rename_preview_batch_fails_only_its_items(
    tmp_path: Path, server: TestClient
) -> None:
    recorder = Recorder(server)
    client = recorder.client()
    items = renameable(server, tmp_path, ["One.mkv", "Two.mkv"])
    recorder.lose.add("/rename-preview-batches")
    preview_items(client, items)
    assert [i.state for i in items] == ["failed", "failed"]
    assert "No response from the server" in items[0].message
    assert client.rename_previews([]) == []
