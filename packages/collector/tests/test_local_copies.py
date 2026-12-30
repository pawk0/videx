"""Comparing and playing local copies from the window: what is asked, said and refused."""

import shutil
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import cast

import pytest
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox

from qt_helpers import add_files, make_window, wait_until
from videx_collector.aligning import AligningCancelled, AligningError
from videx_collector.batch import Cancelled, unchanged_copies
from videx_collector.client import VidexClient
from videx_collector.collecting import CollectedFile
from videx_collector.comparing import CompareSettings, Viewer, launch
from videx_collector.hashing import HashResult, LocalSnapshot
from videx_collector.links import play_link
from videx_collector.locating import Candidate, Located
from videx_collector.ui import local_copies
from videx_collector.ui.main_window import MainWindow
from videx_contracts.api.previews import CollectionResult
from videx_contracts.api.resources import File
from videx_contracts.common import UNKNOWN_TECHNICAL, Fingerprint

pytestmark = pytest.mark.usefixtures("qapp")

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


def record(file_id: int, size: int, filename: str) -> File:
    return File.model_validate(
        {
            "id": file_id,
            "revision": 1,
            "video_id": 42,
            "fingerprint": {"hash_algorithm": "blake3", "full_hash": "a" * 64, "byte_size": size},
            "is_provisional": False,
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
            "filenames": [filename],
            "origins": [],
        }
    )


def write(path: Path, size: int = 1) -> Path:
    path.write_bytes(b"x" * size)
    return path


@pytest.fixture
def window(tmp_path: Path) -> Iterator[MainWindow]:
    window = make_window(tmp_path)
    yield window
    _ = window.close()  # Releases the output of the viewers it started.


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


type Answering = Callable[..., list[str]]


@pytest.fixture
def answering(monkeypatch: pytest.MonkeyPatch) -> Answering:
    """Answer the questions to come with ``answers``, and the file picker with ``picked``;
    returns the questions, as they are asked."""

    def prepare(*answers: QMessageBox.StandardButton, picked: Path | None = None) -> list[str]:
        asked: list[str] = []

        def ask(_parent: object, _title: str, text: str) -> QMessageBox.StandardButton:
            asked.append(text)
            return answers[len(asked) - 1]

        def pick(*_args: object) -> tuple[str, str]:
            return ("" if picked is None else str(picked)), ""

        monkeypatch.setattr(QMessageBox, "question", ask)
        monkeypatch.setattr(QFileDialog, "getOpenFileName", pick)
        return asked

    return prepare


# ------------------------------------------------------------ starting the viewer


def test_a_file_that_is_gone_is_not_compared(tmp_path: Path, window: MainWindow) -> None:
    gone = tmp_path / "gone.mkv"
    assert not window.copies.compare_paths(write(tmp_path / "a.mkv"), gone)
    assert window.copies.status.text() == f"Not compared: {gone} is no longer there."
    assert window.copies.viewers == []


def test_unusable_compare_settings_are_reported(
    tmp_path: Path, window: MainWindow, warnings: list[str]
) -> None:
    a, b = write(tmp_path / "a.mkv"), write(tmp_path / "b.mkv")
    window.settings.compare = CompareSettings("", "{left}", [])
    assert not window.copies.compare_paths(a, b)
    assert warnings == [
        "Check the comparing settings: the compare arguments must contain both {left} and {right}."
    ]
    missing = str(tmp_path / "no-such-viewer")
    window.settings.compare = CompareSettings(missing, "", [])
    assert not window.copies.compare_paths(a, b)
    assert warnings[1].startswith(f"Could not start {missing}: ")
    assert warnings[1].endswith("Set the viewer program in Settings.")
    assert window.copies.viewers == []


def test_a_viewer_that_stops_soon_after_starting_is_reported(
    tmp_path: Path, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_copies, "VIEWER_CHECK_MS", 400)
    script = "import sys; print('no codec'); sys.exit(3)"
    window.settings.compare = CompareSettings(
        sys.executable, f'-c "{script}" {{left}} {{right}}', []
    )
    assert window.copies.compare_paths(write(tmp_path / "a.mkv"), write(tmp_path / "b.mkv"))
    [first] = window.copies.viewers
    wait_until(first.finished)
    wait_until(lambda: "stopped" in window.copies.status.text())
    name = Path(sys.executable).name
    assert window.copies.status.text() == f"{name} stopped: it exited with code 3: no codec"
    # The next comparison lets go of the viewers that have ended.
    assert window.copies.compare_paths(tmp_path / "b.mkv", tmp_path / "a.mkv")
    assert first not in window.copies.viewers and first.output.closed


def test_comparing_needs_two_selected_files(tmp_path: Path, window: MainWindow) -> None:
    add_files(window, [write(tmp_path / "a.mkv")])
    window.table.selectAll()
    window.compare_selected()
    assert window.copies.status.text() == "Select two files to compare."


# ------------------------------------------------------------ choosing a copy


def test_a_catalog_file_that_cannot_be_read_is_not_played(
    window: MainWindow, played: list[Path], warnings: list[str]
) -> None:
    window.copies.use_located("play", [Located(3, None, [], "#3: No such file.")], [], True)
    assert warnings == ["Could not read the catalog file #3: No such file."]
    assert window.copies.status.text() == "Not played." and played == []


@pytest.mark.parametrize("chosen", [True, False])
def test_equally_good_copies_are_offered_to_choose_from(
    tmp_path: Path,
    window: MainWindow,
    played: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    chosen: bool,
) -> None:
    a, b = write(tmp_path / "a.mkv"), write(tmp_path / "b.mkv")
    asked: list[str] = []

    def choose(
        _parent: object, _title: str, text: str, names: Sequence[str], *_args: object
    ) -> tuple[str, bool]:
        asked.append(text)
        return names[1], chosen

    monkeypatch.setattr(QInputDialog, "getItem", choose)
    found = Located(
        3, record(3, 1, "known.mkv"), [Candidate(a, "tag", False), Candidate(b, "tag", False)]
    )
    window.copies.use_located("play", [found], ["D: not a folder", "E: gone", "F: gone"], True)
    assert asked == [
        "Several files match #3 (known.mkv). None is confirmed by hash; choose one:",
    ]
    if chosen:
        assert played == [b]
        assert window.copies.status.text() == (
            "Playing b.mkv in the default player. #3 was matched by its identity tag and size, "
            "not by hash. Some folders could not be read: D: not a folder; E: gone"
        )
    else:
        assert played == [] and window.copies.status.text() == "Not played."


def test_a_file_not_found_is_selected_by_hand(
    tmp_path: Path, window: MainWindow, played: list[Path], answering: Answering
) -> None:
    video = write(tmp_path / "mine.mkv", 5)
    asked = answering(YES, picked=video)
    window.copies.use_located("play", [Located(3, record(3, 5, "known.mkv"), [])], [], True)
    assert asked == [
        "#3 (known.mkv) was not found in the library folders. Select the file yourself?"
    ]
    assert played == [video]
    assert window.copies.status.text().endswith("#3 is a file you selected, not confirmed by hash.")


@pytest.mark.parametrize("anyway", [True, False])
def test_a_selected_file_of_another_size_is_used_only_when_confirmed(
    tmp_path: Path, window: MainWindow, played: list[Path], answering: Answering, anyway: bool
) -> None:
    video = write(tmp_path / "mine.mkv", 5)
    asked = answering(YES, YES if anyway else NO, picked=video)
    window.copies.use_located("play", [Located(3, record(3, 2000, "known.mkv"), [])], [], False)
    assert asked == [
        (
            "#3 (known.mkv) was not found in the list, and no library folders are set in Settings. "
            "Select the file yourself?"
        ),
        (
            "mine.mkv is 5 B (5 bytes), but the catalog file #3 (known.mkv) is 2.0 KB (2000 "
            "bytes), so it is a different file. Play it anyway?"
        ),
    ]
    if anyway:
        assert played == [video]
        assert window.copies.status.text().endswith(
            "#3 is a file you selected with a different size."
        )
    else:
        assert played == [] and window.copies.status.text() == "Not played."


def test_declining_to_select_a_file_compares_nothing(
    tmp_path: Path, window: MainWindow, answering: Answering, warnings: list[str]
) -> None:
    listed = Located(1, None, [Candidate(write(tmp_path / "a.mkv"), "listed", True)])
    absent = Located(2, record(2, 1, "b.mkv"), [])
    for answers, picked in (((NO,), None), ((YES,), None), ((YES,), tmp_path / "gone.mkv")):
        asked = answering(*answers, picked=picked)
        window.copies.say("")
        window.copies.use_located("compare", [listed, absent], [], True)
        assert asked == [
            (
                "#2 (b.mkv), shown on the right was not found in the library folders. Select the "
                "file yourself?"
            )
        ]
        assert window.copies.status.text() == "Not compared."
        assert window.copies.viewers == []
    assert len(warnings) == 1 and warnings[0].startswith("Could not read gone.mkv: ")


# ------------------------------------------------------------ finding the files


def test_only_listed_files_unchanged_since_hashing_are_used(
    tmp_path: Path, window: MainWindow
) -> None:
    def listed(name: str, file_id: int | None) -> CollectedFile:
        path = write(tmp_path / name)
        fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
        item = CollectedFile(path, hashed=HashResult(fingerprint, LocalSnapshot.of(path)))
        if file_id is not None:
            item.result = CollectionResult.model_validate(
                {"file_id": file_id, "created": True, "revision": 1}, strict=False
            )
        window.items.append(item)
        return item

    first = listed("a.mkv", 1)
    _ = listed("copy.mkv", 1)
    changed = listed("changed.mkv", 2)
    _ = listed("unsaved.mkv", None)
    listed("unhashed.mkv", 4).hashed = None
    _ = write(changed.path, 9)
    copies = window.batch.listed_copies([1, 2, 3, 4])
    assert unchanged_copies(copies, lambda: False) == {1: first.path}


def test_a_failed_search_is_reported_beside_the_work(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Client:
        def __enter__(self) -> Client:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    def broken(*_args: object) -> object:
        raise RuntimeError("boom")

    def client() -> VidexClient:
        return cast(VidexClient, Client())

    monkeypatch.setattr(local_copies, "locate", broken)
    monkeypatch.setattr(window.copies, "connect_client", client)
    window.open_link(play_link(7))
    wait_until(lambda: window.copies.lookup is None)
    assert window.copies.status.text() == "Could not look for the files: RuntimeError: boom"
    assert not window.copies.stop_button.isVisibleTo(window)


def test_a_link_needs_the_server_settings(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown: list[str] = []

    def inform(_parent: object, _title: str, text: str) -> QMessageBox.StandardButton:
        shown.append(text)
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "information", inform)
    window.open_link(play_link(7))
    assert shown == ["Set the server URL and API key in Settings first."]
    assert window.copies.lookup is None and window.copies.status.text() == ""


def test_a_link_for_a_listed_file_that_changed_goes_on_to_the_server(
    tmp_path: Path, window: MainWindow, played: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path / "a.mkv")
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    item = CollectedFile(path, hashed=HashResult(fingerprint, LocalSnapshot.of(path)))
    item.result = CollectionResult.model_validate(
        {"file_id": 7, "created": True, "revision": 1}, strict=False
    )
    window.items.append(item)
    _ = write(path, 9)
    asked: list[str] = []

    def no_client() -> None:
        asked.append(window.copies.status.text())

    monkeypatch.setattr(window.copies, "connect_client", no_client)
    window.open_link(play_link(7))
    assert window.copies.status.text() == "Looking for #7…"
    wait_until(lambda: asked)
    assert window.copies.lookup is None and played == []
    assert window.copies.status.text() == ""  # Not left saying that it is looking.


# ------------------------------------------------------------ lining up an extra intro


class LiningUp:
    """A video-compare that only records how it was started, and an offset search that waits
    until ``release`` is set and then gives ``result``."""

    def __init__(self) -> None:
        self.result: float | Exception | None = None
        self.release = threading.Event()
        self.started: list[list[str]] = []
        self.searches = 0

    def find_offset(
        self, _ffprobe: str, _ffmpeg: str, _left: Path, _right: Path, cancelled: Cancelled
    ) -> float | None:
        self.searches += 1
        while not self.release.wait(0.01):
            if cancelled():
                raise AligningCancelled
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def launch(self, argv: Sequence[str]) -> Viewer:
        self.started.append(list(argv))
        return launch([sys.executable, "-c", "pass"])


@pytest.fixture
def lining_up(monkeypatch: pytest.MonkeyPatch) -> Iterator[LiningUp]:
    fake = LiningUp()

    def as_configured(argv: Sequence[str]) -> list[str]:
        return list(argv)

    monkeypatch.setattr(local_copies, "find_offset", fake.find_offset)
    monkeypatch.setattr(local_copies, "launch", fake.launch)
    monkeypatch.setattr(local_copies, "keep_aspect", as_configured)
    monkeypatch.setattr(shutil, "which", Path("/bin").joinpath)
    yield fake
    fake.release.set()


@pytest.mark.parametrize(
    ("result", "options", "note"),
    [
        (2.5, ["--time-shift", "2.500"], "Lined up: the right one has 2.50 s more at the start."),
        (-1.0, ["--time-shift", "-1.000"], "Lined up: the left one has 1.00 s more at the start."),
        (0.004, [], ""),
        (None, [], "Not lined up: no part that both have was found near the start."),
        (AligningError("a.mkv has no video"), [], "Not lined up: a.mkv has no video."),
        (RuntimeError("bug"), [], "Not lined up: RuntimeError: bug."),
    ],
)
def test_files_are_lined_up_before_they_open(
    tmp_path: Path,
    window: MainWindow,
    lining_up: LiningUp,
    result: float | Exception | None,
    options: list[str],
    note: str,
) -> None:
    lining_up.result = result
    a, b = write(tmp_path / "a.mkv"), write(tmp_path / "b.mkv")
    assert window.copies.compare_paths(a, b, ["A note."])
    assert window.copies.status.text() == "Lining up a.mkv with b.mkv…"
    assert lining_up.started == []
    lining_up.release.set()
    wait_until(lambda: lining_up.started)
    [argv] = lining_up.started
    assert argv[0] == "video-compare" and argv[-2:] == [str(a), str(b)]
    assert argv[1 : 1 + len(options)] == options and bool(options) == (len(argv) > 3)
    message = "Comparing a.mkv (left) with b.mkv (right) in video-compare."
    assert window.copies.status.text() == " ".join(filter(None, [message, note, "A note."]))
    assert not window.copies.stop_button.isVisibleTo(window)


def test_lining_up_can_be_skipped(tmp_path: Path, window: MainWindow, lining_up: LiningUp) -> None:
    a, b = write(tmp_path / "a.mkv"), write(tmp_path / "b.mkv")
    assert window.copies.compare_paths(a, b)
    lookup = window.copies.lookup
    assert window.copies.stop_button.text() == "Open without lining up"
    window.copies.stop_button.click()
    assert lining_up.started == [["video-compare", str(a), str(b)]]  # At once.
    assert lookup is not None and lookup.is_set() and window.copies.lookup is None
    assert not window.copies.stop_button.isVisibleTo(window)


def test_a_closing_window_opens_no_viewer(
    tmp_path: Path, window: MainWindow, lining_up: LiningUp
) -> None:
    assert window.copies.compare_paths(write(tmp_path / "a.mkv"), write(tmp_path / "b.mkv"))
    window.copies.stop_lookup()
    wait_until(lambda: window.copies.lookup is None)
    assert lining_up.started == []


def test_files_open_at_once_when_lining_up_is_off_or_ffmpeg_is_missing(
    tmp_path: Path, window: MainWindow, lining_up: LiningUp, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = write(tmp_path / "a.mkv"), write(tmp_path / "b.mkv")
    window.settings.compare = CompareSettings(line_up=False)
    assert window.copies.compare_paths(a, b)
    assert len(lining_up.started) == 1
    window.settings.compare = CompareSettings()
    monkeypatch.setattr(shutil, "which", {"video-compare": "/bin/video-compare"}.get)
    assert window.copies.compare_paths(a, b)
    wait_until(lambda: len(lining_up.started) == 2)
    assert window.copies.status.text().endswith("Not lined up: ffmpeg was not found.")
    assert lining_up.searches == 0
