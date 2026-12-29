"""Compare and play the local copies of files, for rows of the list and for links from the
catalog (docs/DESIGN.md "Comparing local copies").

This runs beside collection and other work, and reports on a line of its own.
"""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import (
    QFileDialog,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QWidget,
)

from videx_collector.batch import Batch, Cancelled, unchanged_copies
from videx_collector.cache import HashCache
from videx_collector.client import VidexClient
from videx_collector.collecting import VIDEO_EXTENSIONS
from videx_collector.comparing import DEFAULT_PROGRAM, Viewer, compare_argv, keep_aspect, launch
from videx_collector.links import CompareRequest, PlayRequest, parse_link
from videx_collector.locating import Candidate, Located, locate
from videx_collector.ui import tasks
from videx_collector.ui.desktop import VIDEO_FILE_FILTER, open_with_default_app
from videx_collector.ui.settings import Settings
from videx_collector.ui.text import format_bytes
from videx_collector.viewer_windows import Placement, ViewerWindows, window_system

VIEWER_CHECK_MS = 3000  # A viewer that fails to open a file usually exits within this time.
VIEWER_PLACE_MS = 50  # How often to look for a new viewer's window, so it moves at once.
VIEWER_FOLLOW_MS = 500  # How often to note where a viewer's window is.


@dataclass(frozen=True, slots=True)
class Wording:
    """How dialogs and messages put what a catalog lookup is for."""

    verb: str
    past: str
    noun: str
    roles: tuple[str, ...]  # Follows each file's label in questions, one per file.


type Purpose = Literal["compare", "play"]
WORDING: dict[Purpose, Wording] = {
    "compare": Wording(
        "Compare", "compared", "Comparison", (", shown on the left", ", shown on the right")
    ),
    "play": Wording("Play", "played", "Playing", ("",)),
}
MATCH_NOTES = {
    "tag": "its identity tag and size",
    "filename": "a filename the catalog knows and its size",
}


def _match_note(file_id: int, candidate: Candidate) -> str:
    if candidate.confirmed:
        return ""
    return f"#{file_id} was matched by {MATCH_NOTES[candidate.kind]}, not by hash."


class LocalCopies(QObject):
    """Finds, compares and plays local copies. ``status`` and ``stop_button`` are for
    ``window`` to lay out; ``connect_client`` gives a client for the catalog, or None after
    telling the user why there is none."""

    def __init__(
        self,
        window: QWidget,
        settings: Settings,
        batch: Batch,
        cache: HashCache | None,
        connect_client: Callable[[], VidexClient | None],
    ) -> None:
        super().__init__(window)
        self.window = window
        self.settings = settings
        self.batch = batch
        self.cache = cache
        self.connect_client = connect_client
        # Set to stop the search for a catalog link's files; None when none is running.
        self.lookup: threading.Event | None = None
        self.viewers: list[Viewer] = []
        self.windows = ViewerWindows(
            window_system(), settings.viewer_placement, self._remember_placement
        )
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._follow_viewers)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setVisible(False)
        self.stop_button = QPushButton("Stop looking")
        self.stop_button.setVisible(False)
        self.stop_button.clicked.connect(self.stop_lookup)

    def _remember_placement(self, placement: Placement) -> None:
        self.settings.viewer_placement = placement

    def close(self) -> None:
        """Stop looking and following. The viewers stay open; only their captured output is
        dropped."""
        self._drop_lookup()
        self.timer.stop()
        self.windows.stop()
        for viewer in self.viewers:
            viewer.close()
        self.viewers = []

    # ------------------------------------------------------------ comparing

    def say(self, text: str) -> None:
        """Report on comparing or playing, on a line of its own beside the work status."""
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def compare_paths(self, left: Path, right: Path, notes: list[str] | None = None) -> bool:
        """Open ``left`` and ``right`` in the configured viewer; False when it did not start."""
        for path in (left, right):
            if not path.is_file():
                self.say(f"Not compared: {path} is no longer there.")
                return False
        compare = self.settings.compare
        program = compare.program or DEFAULT_PROGRAM
        try:
            argv = compare_argv(compare.program, compare.arguments, left, right)
            viewer = launch(keep_aspect(argv))
        except ValueError as exc:
            QMessageBox.warning(self.window, "Videx", f"Check the comparing settings: {exc}.")
            return False
        except OSError as exc:
            QMessageBox.warning(
                self.window,
                "Videx",
                f"Could not start {program}: {exc.strerror or exc}\n\n"
                "Set the viewer program in Settings.",
            )
            return False
        for old in [v for v in self.viewers if v.finished()]:
            old.close()
            self.viewers.remove(old)
        self.viewers.append(viewer)
        self.windows.watch(viewer.process.pid, viewer.finished, time.monotonic())
        self._follow_viewers()
        name = Path(program).name
        message = f"Comparing {left.name} (left) with {right.name} (right) in {name}."
        self.say(" ".join([message, *(notes or [])]))
        QTimer.singleShot(VIEWER_CHECK_MS, self, lambda: self._check_viewer(viewer, name))
        return True

    def _check_viewer(self, viewer: Viewer, name: str) -> None:
        if (failure := viewer.failure()) is not None:
            self.say(f"{name} stopped: {failure}")

    def _follow_viewers(self) -> None:
        """Move a new viewer's window to where the last one was, and note where it goes."""
        if not self.windows.tick(time.monotonic()):
            self.timer.stop()
            return
        placing = self.windows.placing()
        self.timer.start(VIEWER_PLACE_MS if placing else VIEWER_FOLLOW_MS)

    # ------------------------------------------------------------ playing

    def play_path(self, path: Path, notes: list[str] | None = None) -> bool:
        """Open ``path`` in the default video player (docs/DESIGN.md "Playing a local copy");
        False when it was not opened."""
        if not path.is_file():
            self.say(f"Not played: {path} is no longer there.")
            return False
        # A link from any web page can lead here, so only video files are handed to the
        # system: whatever opens other file types could run them.
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            QMessageBox.warning(
                self.window,
                "Videx",
                f"Not played: {path.name} does not have a video file extension.",
            )
            self.say("Not played.")
            return False
        if not open_with_default_app(path):
            QMessageBox.warning(
                self.window, "Videx", f"Could not open {path.name}: no program is set to play it."
            )
            self.say("Not played.")
            return False
        message = f"Playing {path.name} in the default player."
        self.say(" ".join([message, *(notes or [])]))
        return True

    # ------------------------------------------------------------ links from the catalog

    def open_link(self, text: str) -> None:
        """Compare or play what a catalog link names, once local copies are found."""
        match parse_link(text):
            case CompareRequest(left, right):
                self._find("compare", [left, right])
            case PlayRequest(file_id):
                self._find("play", [file_id])
            case None:
                self.say("Ignored a link that is not a comparison or play request.")

    def _find(self, purpose: Purpose, file_ids: list[int]) -> None:
        """Look for local copies on a worker thread, then compare or play them. This runs
        beside collection and other work, and a newer link replaces a search still running.

        The list is tried first; the server is needed only for files not found there."""
        self._drop_lookup()
        copies = self.batch.listed_copies(file_ids)
        if not copies:
            self._search(purpose, file_ids, {})
            return

        def checked(listed: dict[int, Path]) -> None:
            if all(file_id in listed for file_id in file_ids):
                self._use_paths(purpose, [listed[file_id] for file_id in file_ids], [])
                return
            self.say("")  # In case there is no client to go on with.
            self._search(purpose, file_ids, listed)

        self._look(
            purpose, file_ids, lambda cancelled: unchanged_copies(copies, cancelled), checked
        )

    def _search(self, purpose: Purpose, file_ids: list[int], listed: dict[int, Path]) -> None:
        """Look for the files not in ``listed`` in the library folders."""
        client = self.connect_client()
        if client is None:
            return
        folders = [Path(f) for f in self.settings.compare.folders]
        cache = self.cache

        def search(cancelled: Cancelled) -> tuple[list[Located], list[str]]:
            with client:
                return locate(client, file_ids, listed, folders, cache, cancelled)

        def found(value: tuple[list[Located], list[str]]) -> None:
            results, problems = value
            self.use_located(purpose, results, problems, bool(folders))

        self._look(purpose, file_ids, search, found)

    def _look[T](
        self,
        purpose: Purpose,
        file_ids: list[int],
        work: Callable[[Cancelled], T],
        done: Callable[[T], None],
    ) -> None:
        """Run ``work`` on a worker thread as the current lookup; ``done`` gets its result
        unless the lookup is stopped or replaced."""
        lookup = threading.Event()
        self.lookup = lookup
        self.stop_button.setEnabled(True)
        self.stop_button.setVisible(True)
        self.say(f"Looking for {' and '.join(f'#{i}' for i in file_ids)}…")

        def finished(value: T) -> None:
            if self.lookup is not lookup:  # Replaced by a newer link, or the window closed.
                return
            self._end_lookup()
            if lookup.is_set():
                self.say(f"{WORDING[purpose].noun} cancelled.")
                return
            done(value)

        def failed(error: str) -> None:
            if self.lookup is not lookup:
                return
            self._end_lookup()
            self.say(f"Could not look for the files: {error}")

        _ = tasks.start(lambda _: work(lookup.is_set), finished, failed)

    def stop_lookup(self) -> None:
        """Stop looking for a catalog link's files; the search ends before the next folder."""
        if self.lookup is not None and not self.lookup.is_set():
            self.lookup.set()
            self.stop_button.setEnabled(False)
            self.say("Stopping the search…")

    def _drop_lookup(self) -> None:
        """Stop a search still running and ignore its result."""
        if self.lookup is not None:
            self.lookup.set()
            self._end_lookup()

    def _end_lookup(self) -> None:
        self.lookup = None
        self.stop_button.setVisible(False)

    # ------------------------------------------------------------ choosing a copy

    def use_located(
        self, purpose: Purpose, results: list[Located], problems: list[str], searched: bool
    ) -> None:
        """Compare or play the local copies found, asking where a choice is needed."""
        wording = WORDING[purpose]
        notes: list[str] = []
        paths: list[Path] = []
        for result, role in zip(results, wording.roles, strict=True):
            if result.error is not None:
                QMessageBox.warning(
                    self.window, "Videx", f"Could not read the catalog file {result.error}"
                )
                self.say(f"Not {wording.past}.")
                return
            chosen = self._choose_copy(result, role, searched, wording.verb)
            if chosen is None:
                self.say(f"Not {wording.past}.")
                return
            path, note = chosen
            paths.append(path)
            if note:
                notes.append(note)
        if problems:
            notes.append(f"Some folders could not be read: {'; '.join(problems[:2])}")
        self._use_paths(purpose, paths, notes)

    def _use_paths(self, purpose: Purpose, paths: list[Path], notes: list[str]) -> None:
        if purpose == "compare":
            self.compare_paths(paths[0], paths[1], notes)
        else:
            self.play_path(paths[0], notes)

    def _choose_copy(
        self, result: Located, role: str, searched: bool, verb: str
    ) -> tuple[Path, str] | None:
        """The local copy to use for one file, and a note when it was not confirmed by hash.
        ``role`` follows the file's label in questions, such as ", shown on the left"."""
        label = f"#{result.file_id}"
        if result.record is not None and result.record.filenames:
            label += f" ({result.record.filenames[0]})"
        candidates = result.candidates
        if len(candidates) > 1:
            names = [str(c.path) for c in candidates]
            name, ok = QInputDialog.getItem(
                self.window,
                "Choose a file",
                f"Several files match {label}{role}. None is confirmed by hash; choose one:",
                names,
                0,
                False,
            )
            if not ok:
                return None
            candidates = [candidates[names.index(name)]]
        if candidates:
            return candidates[0].path, _match_note(result.file_id, candidates[0])
        return self._pick_copy(result, label, role, searched, verb)

    def _pick_copy(
        self, result: Located, label: str, role: str, searched: bool, verb: str
    ) -> tuple[Path, str] | None:
        where = (
            "in the library folders"
            if searched
            else "in the list, and no library folders are set in Settings"
        )
        answer = QMessageBox.question(
            self.window,
            "Videx",
            f"{label}{role} was not found {where}. Select the file yourself?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return None
        name, _ = QFileDialog.getOpenFileName(
            self.window, f"Select {label}", self.settings.last_folder, VIDEO_FILE_FILTER
        )
        if not name:
            return None
        path = Path(name)
        expected = result.record.fingerprint.byte_size if result.record is not None else None
        try:
            size = path.stat().st_size
        except OSError as exc:
            QMessageBox.warning(self.window, "Videx", f"Could not read {path.name}: {exc.strerror}")
            return None
        if expected is not None and size != expected:
            answer = QMessageBox.question(
                self.window,
                "Videx",
                f"{path.name} is {format_bytes(size)} ({size} bytes), but the catalog file "
                f"{label} is {format_bytes(expected)} ({expected} bytes), so it is a different "
                f"file. {verb} it anyway?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return None
            return path, f"#{result.file_id} is a file you selected with a different size."
        return path, f"#{result.file_id} is a file you selected, not confirmed by hash."
