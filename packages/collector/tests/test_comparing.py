import os
import subprocess
import sys
import threading
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast

import pytest
from keyring.backends.fail import Keyring
from PySide6.QtWidgets import QMessageBox

from qt_helpers import add_files, make_window, wait_until
from videx_collector.batch import Batch, ListedCopy
from videx_collector.cache import CachedFile, HashCache
from videx_collector.client import ApiError, VidexClient
from videx_collector.comparing import (
    CompareSettings,
    can_shift,
    compare_argv,
    keep_aspect,
    launch,
    shift,
)
from videx_collector.credentials import KeyStore
from videx_collector.hashing import LocalSnapshot
from videx_collector.links import (
    CompareRequest,
    PlayRequest,
    compare_link,
    is_link,
    parse_compare_link,
    parse_link,
    parse_play_link,
    play_link,
)
from videx_collector.locating import Candidate, Located, Target, best, locate, search
from videx_collector.ui import local_copies
from videx_collector.ui.dialogs import SettingsDialog
from videx_collector.ui.instance import LinkServer, forward
from videx_collector.ui.main_window import MainWindow
from videx_contracts.api.resources import File
from videx_contracts.common import UNKNOWN_TECHNICAL, Fingerprint

HASH = "3fa9c1d2" + "ab" * 28
OTHER_HASH = "3fa9c1d2" + "cd" * 28

pytestmark = pytest.mark.usefixtures("qapp")


def record(file_id: int, size: int | None, filenames: list[str], full_hash: str = HASH) -> File:
    return File.model_validate(
        {
            "id": file_id,
            "revision": 1,
            "video_id": 42,
            "fingerprint": {"hash_algorithm": "blake3", "full_hash": full_hash, "byte_size": size},
            "is_provisional": size is None,
            "assessment": "unreviewed",
            "derivation_type": None,
            "technical": UNKNOWN_TECHNICAL.model_dump(),
            "flaws": None,
            "probe_checks": None,
            "read_checks": None,
            "detections_complete": None,
            "detections": [],
            "notes": None,
            "parent_file_ids": [],
            "filenames": filenames,
            "origins": [],
        }
    )


def write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


# ------------------------------------------------------------ command line


def test_compare_command_replaces_both_placeholders() -> None:
    left, right = Path("/v/a b.mkv"), Path("/v/c.mkv")
    assert compare_argv("", "", left, right) == ["video-compare", str(left), str(right)]
    assert compare_argv(" /opt/vc ", '-m hstack -t 0.08 "{right}" {left}', left, right) == [
        "/opt/vc",
        "-m",
        "hstack",
        "-t",
        "0.08",
        str(right),
        str(left),
    ]
    assert compare_argv("vc", "--left={left} --right={right}", left, right)[1:] == [
        f"--left={left}",
        f"--right={right}",
    ]


def test_compare_command_substitutes_paths_only_once() -> None:
    tricky = Path("/v/{right}.mkv")
    assert compare_argv("vc", "{left} {right}", tricky, Path("/v/b.mkv"))[1:] == [
        str(tricky),
        str(Path("/v/b.mkv")),
    ]


@pytest.mark.parametrize(
    "arguments", ["{left}", "-x {right}", "{left} {middle}", '"{left} {right}']
)
def test_unusable_compare_arguments_are_rejected(arguments: str) -> None:
    with pytest.raises(ValueError, match="compare arguments"):
        _ = compare_argv("vc", arguments, Path("a"), Path("b"))


def fake_help(monkeypatch: pytest.MonkeyPatch, answer: bytes | Exception) -> list[list[str]]:
    """Make every program answer ``--help`` with ``answer``; the command lines run so far."""
    asked: list[list[str]] = []

    def run(argv: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        asked.append(argv)
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, 0, answer)

    monkeypatch.setattr(subprocess, "run", run)
    return asked


@pytest.mark.parametrize("program", ["video-compare", "/opt/Video-Compare.exe"])
def test_video_compare_is_told_not_to_stretch(
    monkeypatch: pytest.MonkeyPatch, program: str
) -> None:
    asked = fake_help(monkeypatch, b"    -x, --aspect-view-mode\n        initial aspect view mode")
    # First, so that a mode in the configured arguments wins.
    assert keep_aspect([program, "-x", "stretch", "a", "b"]) == [
        program,
        "--aspect-view-mode",
        "original",
        "-x",
        "stretch",
        "a",
        "b",
    ]
    assert asked == [[program, "--help"]]


@pytest.mark.parametrize(
    "answer",
    [b"    -w, --window-size", FileNotFoundError(), subprocess.TimeoutExpired("video-compare", 3)],
)
def test_a_video_compare_without_the_option_is_started_as_configured(
    monkeypatch: pytest.MonkeyPatch, answer: bytes | Exception
) -> None:
    _ = fake_help(monkeypatch, answer)
    assert keep_aspect(["video-compare", "a", "b"]) == ["video-compare", "a", "b"]


def test_other_viewers_are_not_asked_for_help(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = fake_help(monkeypatch, b"--aspect-view-mode")
    assert keep_aspect(["/opt/mpv", "a", "b"]) == ["/opt/mpv", "a", "b"]
    assert asked == []


@pytest.mark.parametrize(
    ("offset", "options"),
    [
        (40, ["--time-shift", "40.000", "--right-filters", "select='lt(n,1)+gte(t,39.500)'"]),
        (-7.32, ["--time-shift", "-7.320", "--left-filters", "select='lt(n,1)+gte(t,6.820)'"]),
        (0.5, ["--time-shift", "0.500"]),  # Nothing worth skipping.
    ],
)
def test_the_viewer_is_told_to_skip_the_extra_start(offset: float, options: list[str]) -> None:
    assert shift(["video-compare", "a", "b"], offset) == ["video-compare", *options, "a", "b"]


def test_the_viewer_gets_filters_in_place_of_its_own() -> None:
    argv, skip = ["video-compare", "a", "b"], "select='lt(n,1)+gte(t,39.500)'"
    assert shift(argv, 0) == argv
    assert shift(argv, 0, ("bwdif", "")) == [
        "video-compare",
        "--no-auto-filters",
        *("--left-filters", "bwdif"),
        *("a", "b"),
    ]
    assert shift(argv, 40, ("bwdif", "hflip"))[3:-2] == [
        "--no-auto-filters",
        *("--left-filters", "bwdif"),
        *("--right-filters", f"{skip},hflip"),
    ]
    assert shift(argv, -40, ("bwdif", ""))[3:-2] == [
        "--no-auto-filters",
        *("--left-filters", f"{skip},bwdif"),
    ]


@pytest.mark.parametrize("configured", [["-l", "yadif"], ["-ryadif"], ["--filters=yadif"]])
def test_configured_filters_are_not_replaced(configured: list[str]) -> None:
    argv = shift(["video-compare", *configured, "a", "b"], 40)
    assert argv == ["video-compare", "--time-shift", "40.000", *configured, "a", "b"]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["video-compare", "a", "b"], True),
        (["/opt/Video-Compare.exe", "-m", "hstack", "a", "b"], True),
        (["/opt/mpv", "a", "b"], False),
        (["video-compare", "-t", "0.08", "a", "b"], False),
        (["video-compare", "--time-shift=2", "a", "b"], False),
        (["video-compare", "-o", "my.opt", "a", "b"], False),
    ],
)
def test_only_video_compare_without_a_shift_of_its_own_is_shifted(
    argv: list[str], expected: bool
) -> None:
    assert can_shift(argv) is expected


def test_a_viewer_that_fails_reports_its_output() -> None:
    script = "import sys; print('cannot open', sys.argv[1]); sys.exit(3)"
    viewer = launch([sys.executable, "-c", script, "left.mkv"])
    wait_until(viewer.finished)
    failure = viewer.failure()
    assert failure is not None
    assert "code 3" in failure and "cannot open left.mkv" in failure
    viewer.close()

    fine = launch([sys.executable, "-c", "pass"])
    wait_until(fine.finished)
    assert fine.failure() is None
    fine.close()


def test_a_missing_viewer_raises_os_error(tmp_path: Path) -> None:
    with pytest.raises(OSError):  # noqa: PT011 — the platform decides which OSError
        _ = launch([str(tmp_path / "no-such-viewer")])


# ------------------------------------------------------------ links


def test_compare_links_carry_two_file_numbers_only() -> None:
    assert parse_compare_link(compare_link(12, 34)) == (12, 34)
    assert parse_compare_link("VIDEX-COLLECTOR://Compare/?left=1&right=2") == (1, 2)
    assert is_link("videx-collector://anything")
    assert not is_link("https://example.com")


@pytest.mark.parametrize(
    "link",
    [
        "videx-collector://compare?left=12&right=12",
        "videx-collector://compare?left=0&right=3",
        "videx-collector://compare?left=-1&right=3",
        "videx-collector://compare?left=1&right=2&program=calc",
        "videx-collector://compare?left=1&left=2&right=3",
        "videx-collector://compare?left=1",
        "videx-collector://compare?left=%C2%B2&right=3",  # A superscript digit.
        "videx-collector://compare?left=1&right=99999999999999999999",
        "videx-collector://compare/C:/Windows?left=1&right=2",
        "videx-collector://compare?left=1&right=2#x",
        "videx-collector://rename?left=1&right=2",
        "videx-collector://compare?left=1&right=2" + "&" * 300,
        "https://compare?left=1&right=2",
    ],
)
def test_anything_else_in_a_link_is_refused(link: str) -> None:
    assert parse_compare_link(link) is None


def test_play_links_carry_one_file_number_only() -> None:
    assert parse_play_link(play_link(12)) == 12
    assert parse_play_link("VIDEX-COLLECTOR://Play/?file=7") == 7
    assert parse_link(play_link(12)) == PlayRequest(12)
    assert parse_link(compare_link(1, 2)) == CompareRequest(1, 2)


@pytest.mark.parametrize(
    "link",
    [
        "videx-collector://play?file=0",
        "videx-collector://play?file=1&file=2",
        "videx-collector://play?file=1&program=calc",
        "videx-collector://play?file=C:/Windows/notepad.exe",
        "videx-collector://play?left=1",
        "videx-collector://play/C:/Windows?file=1",
        "videx-collector://play?file=1#x",
        "videx-collector://open?file=1",
        "videx-collector://compare?file=1",
    ],
)
def test_anything_else_in_a_play_link_is_refused(link: str) -> None:
    assert parse_play_link(link) is None
    assert parse_link(link) is None


def in_another_collector(code: str, name: str) -> subprocess.Popen[bytes]:
    """Run ``code`` in a separate process, as a second collector would; ``name`` is the
    socket name. It exits with 0 when ``result`` ends up true."""
    script = (
        "import sys\n"
        "from PySide6.QtCore import QCoreApplication\n"
        "from videx_collector.ui.instance import LinkServer, forward\n"
        "app = QCoreApplication([])\n"
        "name = sys.argv[1]\n"
        f"{code}\n"
        "sys.exit(0 if result else 1)\n"
    )
    return subprocess.Popen([sys.executable, "-c", script, name])


def finish(process: subprocess.Popen[bytes]) -> int:
    """Wait for ``process`` while this process keeps answering on its socket."""
    wait_until(lambda: process.poll() is not None, seconds=20)
    return process.wait(timeout=5)


def test_a_link_reaches_the_running_collector() -> None:
    received: list[str] = []
    name = f"videx-collector-test-{os.getpid()}"
    server = LinkServer(received.append, name=name)
    assert server.listen()
    link = compare_link(5, 6)
    assert finish(in_another_collector(f"result = forward({link!r}, name)", name)) == 0
    wait_until(lambda: received)
    assert received == [link]
    # A second collector finds the first one answering and leaves the name to it.
    second = "result = not LinkServer(print, name=name).listen()"
    assert finish(in_another_collector(second, name)) == 0
    # Every connection is let go once its collector leaves. Closing the server before that
    # leaves a Windows pipe busy, and a connection attempt then waits 5 s, whatever its timeout.
    wait_until(lambda: not server.pending)
    server.server.close()
    assert not forward(link, name)


def test_a_link_the_running_collector_takes_is_never_reported_unsent() -> None:
    # The running collector drops each connection as soon as it has read the link. A collector
    # that took that for a failure would open the link a second time in its own window.
    received: list[str] = []
    name = f"videx-collector-test-takes-{os.getpid()}"
    server = LinkServer(received.append, name=name)
    assert server.listen()
    links = [compare_link(n, n + 1) for n in range(1, 21)]
    code = f"result = all([forward(link, name) for link in {links!r}])"
    assert finish(in_another_collector(code, name)) == 0
    wait_until(lambda: len(received) == len(links))
    assert received == links
    wait_until(lambda: not server.pending)
    server.server.close()


# ------------------------------------------------------------ finding local copies


def test_folders_are_searched_by_identity_tag_and_known_filename(tmp_path: Path) -> None:
    library, downloads = tmp_path / "library", tmp_path / "downloads"
    tagged = write(library / "deep" / "Show [1080p][vx-v7-3fa9c1d2].mkv", 10)
    named = write(downloads / "RELEASE.MKV", 10)
    _ = write(library / "Show [vx-v42-ffffffff].mkv", 10)  # Another file's tag.
    _ = write(library / "wrong size [vx-v42-3fa9c1d2].mkv", 11)
    _ = write(library / "release.mkv.part", 10)  # Not a video file.
    target = Target.of(record(1, 10, ["release.mkv"]))
    found = search([target], [library, downloads, library / "deep"], None)
    assert sorted(found.found[1], key=lambda c: c.path) == [
        Candidate(named, "filename", False),
        Candidate(tagged, "tag", False),  # Listed once, though two folders contain it.
    ]
    assert best(found.found[1]) == [Candidate(tagged, "tag", False)]
    assert found.problems == []


def test_hash_cache_confirms_or_excludes_candidates(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    same = write(tmp_path / "lib" / "a [vx-v1-3fa9c1d2].mkv", 10)
    different = write(tmp_path / "lib" / "b [vx-v1-3fa9c1d2].mkv", 10)
    unknown = write(tmp_path / "lib" / "c [vx-v1-3fa9c1d2].mkv", 10)
    for path, full_hash in ((same, HASH), (different, OTHER_HASH)):
        snapshot = LocalSnapshot.of(path)
        cache.store(
            path,
            CachedFile(
                Fingerprint(hash_algorithm="blake3", full_hash=full_hash, byte_size=10),
                snapshot,
                snapshot.mtime_ns + 10_000_000_000,
            ),
        )
    found = search([Target.of(record(1, 10, []))], [tmp_path / "lib"], cache).found[1]
    assert sorted(found, key=lambda c: c.path) == [
        Candidate(same, "tag", True),
        Candidate(unknown, "tag", False),
    ]
    assert best(found) == [Candidate(same, "tag", True)]


def test_best_keeps_equally_good_unconfirmed_candidates_but_one_confirmed() -> None:
    a, b = Candidate(Path("a"), "tag", False), Candidate(Path("b"), "tag", False)
    assert best([Candidate(Path("c"), "filename", False), a, b]) == [a, b]
    confirmed = [Candidate(Path("d"), "filename", True), Candidate(Path("e"), "filename", True)]
    assert best([a, *confirmed]) == confirmed[:1]
    assert best([]) == []


def test_records_without_size_and_missing_folders(tmp_path: Path) -> None:
    _ = write(tmp_path / "x.mkv", 10)
    found = search([Target.of(record(1, None, ["x.mkv"]))], [tmp_path], None)
    assert found.found == {1: []}
    missing = search([Target.of(record(1, 10, ["x.mkv"]))], [tmp_path / "gone"], None)
    assert missing.found == {1: []}
    assert missing.problems == [f"{tmp_path / 'gone'}: not a folder"]


class FakeSource:
    def __init__(self, records: dict[int, File]) -> None:
        self.records = records
        self.asked: list[int] = []

    def file(self, file_id: int) -> File:
        self.asked.append(file_id)
        if file_id not in self.records:
            raise ApiError(404, "not_found", "No such file.", {}, retryable=False)
        return self.records[file_id]


def test_locate_uses_the_list_first_and_reads_records_for_the_rest(tmp_path: Path) -> None:
    listed = write(tmp_path / "listed.mkv", 3)
    other = write(tmp_path / "lib" / "other.mkv", 4)
    source = FakeSource({2: record(2, 4, ["other.mkv"])})
    results, problems = locate(source, [1, 2, 3], {1: listed}, [tmp_path / "lib"])
    assert source.asked == [2, 3]
    assert problems == []
    assert results[0].candidates == [Candidate(listed, "listed", True)]
    assert results[1].record is not None
    assert results[1].candidates == [Candidate(other, "filename", False)]
    assert results[2].error is not None and results[2].error.startswith("#3: ")


# ------------------------------------------------------------ the collector window


def recording_viewer(window: MainWindow, out: Path) -> None:
    """Configure a 'viewer' that writes the paths it was given to ``out``.

    It writes a temporary file and renames it, so ``out`` appears only once complete:
    a test waiting for it to exist would otherwise read it while it is still empty."""
    script = (
        "import os, sys; t = sys.argv[1] + '.tmp'; "
        "open(t, 'w').write('\\n'.join(sys.argv[2:])); os.replace(t, sys.argv[1])"
    )
    window.settings.compare = CompareSettings(
        sys.executable, f'-c "{script}" "{out}" {{left}} {{right}}', []
    )


def test_compare_settings_survive_a_restart(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    saved = CompareSettings("C:/video-compare.exe", "-m hstack {left} {right}", ["D:/V"], False)
    window.settings.compare = saved
    window.settings.store.sync()
    assert make_window(tmp_path).settings.compare == saved
    dialog = SettingsDialog(None, "", "", KeyStore(backend=Keyring()), saved)
    assert dialog.compare_settings() == saved


@pytest.fixture
def window(tmp_path: Path) -> Iterator[MainWindow]:
    """A window for tests that start viewers: closing it releases their captured output,
    which would otherwise be freed (and warned about) during some later test."""
    window = make_window(tmp_path)
    yield window
    _ = window.close()


def test_two_listed_files_open_in_the_viewer(tmp_path: Path, window: MainWindow) -> None:
    out = tmp_path / "args.txt"
    recording_viewer(window, out)
    a, b = write(tmp_path / "a.mkv", 1), write(tmp_path / "b b.mkv", 1)
    add_files(window, [a, b])
    window.table.selectAll()
    window.compare_selected()
    wait_until(out.exists)
    assert out.read_text().splitlines() == [str(a), str(b)]
    assert "Comparing a.mkv (left) with b b.mkv (right)" in window.copies.status.text()


def test_located_files_are_compared_with_a_note_when_unconfirmed(
    tmp_path: Path, window: MainWindow
) -> None:
    out = tmp_path / "args.txt"
    recording_viewer(window, out)
    a, b = write(tmp_path / "a.mkv", 1), write(tmp_path / "b.mkv", 1)
    window.copies.use_located(
        "compare",
        [
            Located(1, None, [Candidate(a, "listed", True)]),
            Located(2, record(2, 1, ["b.mkv"]), [Candidate(b, "tag", False)]),
        ],
        [],
        searched=True,
    )
    wait_until(out.exists)
    assert out.read_text().splitlines() == [str(a), str(b)]
    assert (
        "#2 was matched by its identity tag and size, not by hash." in window.copies.status.text()
    )


def test_links_other_than_comparisons_are_ignored(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    window.open_link("videx-collector://compare?left=1&right=2&program=calc")
    assert window.copies.status.text() == "Ignored a link that is not a comparison or play request."


# ------------------------------------------------------------ playing


@pytest.fixture
def played(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Paths handed to the default player, which is never really started."""
    opened: list[Path] = []

    def fake(path: Path) -> bool:
        opened.append(path)
        return True

    monkeypatch.setattr(local_copies, "open_with_default_app", fake)
    return opened


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    shown: list[str] = []

    def warn(_parent: object, _title: str, text: str) -> QMessageBox.StandardButton:
        shown.append(text)
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "warning", warn)
    return shown


def test_a_located_file_is_played_with_a_note_when_unconfirmed(
    tmp_path: Path, window: MainWindow, played: list[Path]
) -> None:
    video = write(tmp_path / "a.mkv", 1)
    window.copies.use_located(
        "play",
        [Located(3, record(3, 1, ["a.mkv"]), [Candidate(video, "filename", False)])],
        [],
        True,
    )
    assert played == [video]
    assert window.copies.status.text() == (
        "Playing a.mkv in the default player. "
        "#3 was matched by a filename the catalog knows and its size, not by hash."
    )


def test_only_video_files_are_played(
    tmp_path: Path, window: MainWindow, played: list[Path], warnings: list[str]
) -> None:
    script = write(tmp_path / "setup.exe", 1)
    assert not window.copies.play_path(script)
    assert played == []
    assert warnings == ["Not played: setup.exe does not have a video file extension."]
    assert not window.copies.play_path(tmp_path / "gone.mkv")
    assert window.copies.status.text().startswith("Not played: ")


def test_a_player_that_cannot_open_the_file_is_reported(
    tmp_path: Path, window: MainWindow, monkeypatch: pytest.MonkeyPatch, warnings: list[str]
) -> None:
    def refuse(_path: Path) -> bool:
        return False

    monkeypatch.setattr(local_copies, "open_with_default_app", refuse)
    assert not window.copies.play_path(write(tmp_path / "a.mkv", 1))
    assert warnings == ["Could not open a.mkv: no program is set to play it."]
    assert window.copies.status.text() == "Not played."


def list_copy(monkeypatch: pytest.MonkeyPatch, file_id: int, path: Path) -> None:
    """Make ``path`` the only listed copy of a catalog file."""
    copy = ListedCopy(file_id, path, LocalSnapshot.of(path))

    def listed(_self: Batch, file_ids: Collection[int]) -> list[ListedCopy]:
        return [copy] if file_id in file_ids else []

    monkeypatch.setattr(Batch, "listed_copies", listed)


def test_a_play_link_for_a_listed_file_plays_it(
    tmp_path: Path, window: MainWindow, played: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    video = write(tmp_path / "a.mkv", 1)

    list_copy(monkeypatch, 5, video)
    window.open_link(play_link(5))
    wait_until(lambda: played)
    assert played == [video]


# ------------------------------------------------------------ links while the collector works


class NullClient:
    def __enter__(self) -> NullClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class SlowSearch:
    """Stands in for ``locate``: each call finds ``found`` once ``release`` is set, or stops
    early when its ``cancelled`` says so."""

    def __init__(self, found: Path) -> None:
        self.found = found
        self.release = threading.Event()
        self.calls: list[list[int]] = []

    def __call__(
        self,
        _source: object,
        file_ids: Sequence[int],
        _listed: Mapping[int, Path],
        _folders: Sequence[Path],
        _cache: object = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[list[Located], list[str]]:
        self.calls.append(list(file_ids))
        while not self.release.wait(0.01):
            if cancelled is not None and cancelled():
                break
        located = [Located(i, None, [Candidate(self.found, "listed", True)]) for i in file_ids]
        return located, []


@pytest.fixture
def collecting(window: MainWindow) -> Iterator[MainWindow]:
    """The window, busy as while it collects."""
    window._busy(True, cancellable=True)  # pyrefly: ignore[protected-access]
    window.status.setText("Hashing big.mkv")
    yield window
    window._busy(False)  # pyrefly: ignore[protected-access] — else closing asks to stop.


@pytest.fixture
def slow_search(
    tmp_path: Path, collecting: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SlowSearch]:
    """Link searches in the busy window wait for ``release``."""
    fake = SlowSearch(write(tmp_path / "found.mkv", 1))
    monkeypatch.setattr(local_copies, "locate", fake)

    def client() -> VidexClient:
        return cast(VidexClient, NullClient())

    monkeypatch.setattr(collecting.copies, "connect_client", client)
    yield fake
    fake.release.set()


def test_a_link_for_a_listed_file_opens_while_the_collector_works(
    tmp_path: Path, collecting: MainWindow, played: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    window = collecting
    video = write(tmp_path / "a.mkv", 1)

    list_copy(monkeypatch, 5, video)
    window.open_link(play_link(5))
    wait_until(lambda: played)
    assert played == [video]
    assert window.copies.status.text() == "Playing a.mkv in the default player."
    assert window.status.text() == "Hashing big.mkv"
    assert window.running and not window.collect_button.isEnabled()


def test_a_link_is_searched_for_beside_the_work_and_leaves_it_alone(
    window: MainWindow, played: list[Path], slow_search: SlowSearch
) -> None:
    window.open_link(play_link(7))
    assert window.copies.status.text() == "Looking for #7…"
    assert window.copies.stop_button.isVisibleTo(window)
    assert window.cancel_button.isVisibleTo(window)  # Still the collection's own.
    slow_search.release.set()
    wait_until(lambda: played)
    assert played == [slow_search.found]
    assert window.copies.status.text() == "Playing found.mkv in the default player."
    assert not window.copies.stop_button.isVisibleTo(window)
    assert window.running and not window.collect_button.isEnabled()
    assert window.status.text() == "Hashing big.mkv"
    assert not window.cancel_event.is_set()


def test_a_newer_link_replaces_a_search_still_running(
    window: MainWindow, played: list[Path], slow_search: SlowSearch
) -> None:
    window.open_link(play_link(7))
    first = window.copies.lookup
    window.open_link(play_link(8))
    assert first is not None and first.is_set()  # The first search stops at its next check.
    assert window.copies.status.text() == "Looking for #8…"
    wait_until(lambda: len(slow_search.calls) == 2)
    slow_search.release.set()
    wait_until(lambda: played)
    wait_until(lambda: window.copies.lookup is None)
    assert played == [slow_search.found]  # Only once: the replaced search's result is ignored.


def test_stopping_a_search_leaves_the_collection_running(
    window: MainWindow, played: list[Path], slow_search: SlowSearch
) -> None:
    window.open_link(compare_link(7, 8))
    window.copies.stop_button.click()
    wait_until(lambda: window.copies.lookup is None)
    assert played == [] and slow_search.calls == [[7, 8]]
    assert window.copies.status.text() == "Comparison cancelled."
    assert window.running and not window.cancel_event.is_set()
