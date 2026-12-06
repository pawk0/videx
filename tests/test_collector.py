"""The collector's work: reading files, the hash cache, catalog links, the disk, and jobs run
against a real server."""

import os
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from conftest import KEY
from videx.collector import disk, links, rows
from videx.collector.cache import RACY_WINDOW_NS, HashCache, Known
from videx.collector.client import Client, ServerError, base_url
from videx.collector.media import MediaError, Probe, Snapshot, fingerprint, inspect, technical
from videx.collector.system import viewer_command
from videx.wire import FileInfo, RenameBlocked, RenameReady, Technical

FFMPEG = shutil.which("ffmpeg")


def _probe(**stream: object) -> Probe:
    video = {"codec_type": "video", "codec_name": "h264", "width": 720, "height": 576, **stream}
    data = {"streams": [video], "format": {"format_name": "mov,mp4", "duration": "1.5"}}
    return Probe.model_validate(data)


@pytest.mark.parametrize(
    ("stream", "size", "scan"),
    [
        ({"field_order": "progressive"}, (720, 576), "progressive"),
        ({"field_order": "tt", "sample_aspect_ratio": "16:15"}, (768, 576), "interlaced"),
        ({"side_data_list": [{"rotation": -90}]}, (576, 720), None),
        ({"tags": {"rotate": "45"}}, None, None),
        ({"width": "garbage", "field_order": 7}, None, None),  # Bad values become unknown.
    ],
)
def test_technical(
    stream: dict[str, object], size: tuple[int, int] | None, scan: str | None
) -> None:
    found, warnings = technical(_probe(**stream), Path("a.mp4"))
    assert ((found.width, found.height) if found.width else None) == size
    assert (found.scan_type, found.duration_us, found.container) == (scan, 1_500_000, "mp4")
    assert ("The scan type is unknown." in warnings) == (scan is None)


def test_technical_without_video() -> None:
    probe = Probe.model_validate({"streams": [{"codec_type": "audio"}], "format": {}})
    assert technical(probe, Path("a.mka")) == (
        Technical(),
        ["No video stream was found.", "The duration is unknown."],
    )


@pytest.fixture(scope="module")
def clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if FFMPEG is None:
        pytest.skip("FFmpeg is not installed")
    path = tmp_path_factory.mktemp("media") / "Clip.mkv"
    lavfi = ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", "1"]
    subprocess.run([FFMPEG, "-v", "error", *lavfi, "-c:v", "mpeg4", str(path)], check=True)
    return path


def test_inspect_a_real_file(clip: Path) -> None:
    found, _ = inspect(clip)
    assert (found.video_codec, found.width, found.height, found.container) == (
        "mpeg4",
        320,
        240,
        "matroska",
    )


def test_fingerprint_and_cache(tmp_path: Path) -> None:
    path = tmp_path / "a.mkv"
    path.write_bytes(b"x" * 1000)
    seen: list[int] = []
    found, snapshot = fingerprint(path, lambda done, _: seen.append(done), lambda: False)
    assert (found.byte_size, seen[-1], snapshot) == (1000, 1000, Snapshot.of(path))
    cache = HashCache(tmp_path / "cache" / "hashes.sqlite3")
    assert cache.lookup(path, snapshot) is None
    cache.store(path, snapshot, Known(found, snapshot.mtime_ns, None))
    assert cache.lookup(path, snapshot) is None  # Hashed too soon after a change to trust.
    inspection = (Technical(width=2, height=2), ["note"])
    cache.store(path, snapshot, Known(found, snapshot.mtime_ns + RACY_WINDOW_NS, inspection))
    hit = cache.lookup(path, snapshot)
    assert hit is not None
    assert (hit.fingerprint, hit.inspection) == (found, inspection)
    os.utime(path, ns=(snapshot.mtime_ns + 1, snapshot.mtime_ns + 1))
    assert cache.lookup(path, Snapshot.of(path)) is None


@pytest.mark.parametrize(
    ("text", "link"),
    [
        ("videx-collector://compare?left=1&right=2", links.Compare(1, 2)),
        ("VIDEX-COLLECTOR://play?file=12", links.Play(12)),
        ("videx-collector://compare?left=1&right=1", None),
        ("videx-collector://compare?left=1&right=2&program=x", None),
        ("videx-collector://play?file=12#x", None),
        ("videx-collector://play/x?file=12", None),
        ("videx-collector://play?file=-1", None),
        ("videx-collector://play?file=1&file=2", None),
        ("https://play?file=1", None),
        ("videx-collector://play?file=" + "1" * 200, None),
    ],
)
def test_links(text: str, link: links.Link | None) -> None:
    assert links.parse(text) == link


def test_viewer_command() -> None:
    left, right = Path("a {right}.mkv"), Path("b.mkv")
    assert viewer_command("", "", left, right) == ["video-compare", str(left), str(right)]
    assert viewer_command("mpv", "--x={left} {right}", left, right) == [
        "mpv",
        f"--x={left}",
        str(right),
    ]
    with pytest.raises(ValueError, match="both"):
        viewer_command("mpv", "{left}", left, right)


def test_base_url() -> None:
    assert base_url(" http://catalog.local:8000/ ") == "http://catalog.local:8000"
    for bad in ("catalog.local", "ftp://x", "http://x/path?q=1"):
        with pytest.raises(ValueError, match="address"):
            base_url(bad)


def test_disk(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    for name in ("a.mkv", "notes.txt", "sub/b.MP4", "c.avi"):
        (tmp_path / name).write_bytes(b"0" * 10)
    named = tmp_path / "notes.txt"
    assert [p.name for p in disk.videos_in([tmp_path, named], subfolders=True)] == [
        "a.mkv",
        "c.avi",
        "b.MP4",
        "notes.txt",
    ]
    assert len(disk.videos_in([tmp_path], subfolders=False)) == 2
    source = tmp_path / "a.mkv"
    assert disk.destination_problem(source, "c.avi") == "a file with that name already exists"
    assert disk.destination_problem(source, "A.mkv") is None  # Only the case changes.
    assert disk.destination_problem(source, "a?.mkv", "win32") is not None
    assert disk.destination_problem(source, "CON.mkv", "win32") is not None
    assert disk.destination_problem(source, "../x.mkv") is not None
    with pytest.raises(FileExistsError):
        disk.rename_no_replace(source, tmp_path / "c.avi")
    disk.rename_no_replace(source, tmp_path / "d.mkv")
    assert not source.exists()
    assert (tmp_path / "d.mkv").exists()


def test_search(tmp_path: Path) -> None:
    (tmp_path / "old name.mkv").write_bytes(b"0" * 10)
    (tmp_path / "x [vx-v1-abcdef12].mkv").write_bytes(b"0" * 10)
    (tmp_path / "wrong size [vx-v1-abcdef12].mkv").write_bytes(b"0" * 9)
    info = FileInfo(
        id=7,
        video_id=1,
        assessment="kept",
        full_hash="abcdef12" + "0" * 56,
        byte_size=10,
        filenames=["Old Name.mkv"],
        restorable=[],
    )
    found, problems = disk.search([info], [tmp_path, tmp_path / "gone"], None, lambda: False)
    assert sorted(c.path.name for c in found[7]) == ["old name.mkv", "x [vx-v1-abcdef12].mkv"]
    assert len(problems) == 1


# ---------------------------------------------------------------- against the server


@pytest.fixture
def client(server: str) -> Client:
    return Client(server, KEY)


def _collected(client: Client, path: Path, cache: HashCache | None = None) -> rows.Changed:
    events: list[rows.Progress] = []
    reader = rows.Reader("/nonexistent/ffprobe", cache, lambda: False)
    rows.collect(client, [(0, path)], "example.org", reader, events.append)
    last = events[-1]
    assert isinstance(last, rows.Changed)
    return last


def _identified(client: Client, server: str, saved: rows.Saved) -> rows.Saved:
    """Assign the file to a new video in the catalog's pages, then catch up with that."""
    with httpx.Client(base_url=server) as browser:
        browser.post("/sign-in", data={"api_key": KEY})
        browser.post("/videos", data={"name": "Some Movie"})
        browser.post(f"/files/{saved.entry.file_id}/assign", data={"video": "v1", "back": "/"})
    events: list[rows.Progress] = []
    rows.refresh(client, [(0, saved)], events.append)
    (refreshed,) = events
    assert isinstance(refreshed, rows.Changed)
    assert isinstance(refreshed.state, rows.Saved)
    return refreshed.state


def test_collect_rename_and_restore(client: Client, server: str, tmp_path: Path) -> None:
    path = tmp_path / "Some Movie.mkv"
    path.write_bytes(b"a" * 1000)
    old = time.time() - 60  # Long enough ago for the cache to trust the hash.
    os.utime(path, (old, old))
    cache = HashCache(tmp_path / "cache.sqlite3")
    saved = _collected(client, path, cache).state
    assert isinstance(saved, rows.Saved)
    status, record, tag = rows.describe(rows.Row(path, saved))
    assert status.startswith("Added to the catalog · It was not inspected")
    assert (record, tag) == ("#1 · unidentified · unreviewed", "absent")
    assert isinstance(rows.plan(client, path, saved), RenameBlocked)

    refreshed = _identified(client, server, saved)
    plan = rows.plan(client, path, refreshed)
    assert isinstance(plan, RenameReady)
    assert plan.new_filename.startswith("Some Movie [vx-v1-")

    renamed = rows.rename(client, 0, path, refreshed, plan.new_filename)
    assert renamed.path is not None
    assert renamed.path.exists()
    assert rows.describe(rows.Row(renamed.path, renamed.state))[2] == "consistent"
    assert client.files([1])[0].restorable == ["Some Movie.mkv"]

    again = _collected(client, renamed.path, cache).state  # Read from the cache this time.
    assert isinstance(again, rows.Saved)
    assert again.local.cached


def test_unreachable_server(tmp_path: Path) -> None:
    path = tmp_path / "a.mkv"
    path.write_bytes(b"a")
    gone = Client("http://127.0.0.1:9", KEY)
    assert isinstance(_collected(gone, path).state, rows.Failed)
    with pytest.raises(ServerError):
        gone.info()


def test_wrong_key(server: str) -> None:
    with pytest.raises(ServerError, match="API key"):
        Client(server, "x" * 40).info()


def test_fingerprint_of_a_file_that_changes(tmp_path: Path) -> None:
    path = tmp_path / "growing.mkv"
    path.write_bytes(b"a" * 10)

    def grow(done: int, _: int) -> None:
        if done == 10:
            with path.open("ab") as handle:
                handle.write(b"b")

    with pytest.raises(MediaError, match="changed"):
        fingerprint(path, grow, lambda: False)
