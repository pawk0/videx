"""The collector's window: a list of files, and buttons that collect, rename and tidy them.

One job runs at a time, in the background. Rows change only here, from the states jobs report.
"""

import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import override

from PySide6.QtCore import QFile, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QDragEnterEvent, QDropEvent, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from videx.collector import disk, links, rows
from videx.collector.cache import HashCache
from videx.collector.client import Client
from videx.collector.dialogs import RenameDialog, Settings, SettingsDialog
from videx.collector.media import VIDEO_EXTENSIONS
from videx.collector.rows import Changed, Failed, Reading, Row, Saved, Unreported, Waiting
from videx.collector.system import KeyStore, launch, start, viewer_command
from videx.wire import RenamePlan, RenameReady

COLUMNS = ("File", "Folder", "Status", "Catalog", "Tag", "Size")


class Window(QMainWindow):
    def __init__(self, cache: HashCache | None) -> None:
        super().__init__()
        self.setWindowTitle("Videx Collector")
        self.setAcceptDrops(True)
        self.resize(1200, 700)
        self.cache, self.keys, self.settings = cache, KeyStore(), Settings.load()
        self.rows: list[Row] = []
        self.stop = threading.Event()
        self.busy = False
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        self.origin = QLineEdit(placeholderText="Where these files came from: site, page, magnet")
        self.progress, self.message = QProgressBar(), QLabel()
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addLayout(self._buttons())
        layout.addWidget(self.table)
        layout.addWidget(self.message)
        self.setCentralWidget(page)
        self._menu()

    def _buttons(self) -> QVBoxLayout:
        top, jobs = QHBoxLayout(), QHBoxLayout()
        for layout, label, action in (
            (top, "Settings…", self.open_settings),
            (top, "Add files…", self.add_files),
            (top, "Add folder…", self.add_folder),
            (top, "Clear", self.clear),
            (jobs, "Collect", self.collect),
            (jobs, "Refresh", self.refresh),
            (jobs, "Rename…", self.rename),
            (jobs, "Restore name…", self.restore),
            (jobs, "Trash rejected…", self.trash),
            (jobs, "Stop", self.stop.set),
        ):
            button = QPushButton(label)
            button.clicked.connect(action)
            layout.addWidget(button)
        top.addWidget(self.origin, 1)
        jobs.addWidget(self.progress)
        both = QVBoxLayout()
        both.addLayout(top)
        both.addLayout(jobs)
        return both

    def _menu(self) -> None:
        """The table's right-click menu, acting on the selected rows."""
        for label, act in (
            ("Open in catalog", self.open_in_catalog),
            ("Show in folder", lambda: self._each(lambda r: _open(r.path.parent))),
            ("Play", lambda: self._each(lambda r: self.play(r.path))),
            ("Compare side by side", self.compare_selected),
            ("Copy path", self.copy_paths),
            ("Remove from list", self.remove),
        ):
            action = QAction(label, self.table)
            action.triggered.connect(act)
            self.table.addAction(action)

    # ------------------------------------------------------------ the list

    def say(self, text: str) -> None:
        self.message.setText(text)

    def add(self, paths: list[Path]) -> None:
        known = {r.path for r in self.rows}
        subfolders = self.settings.subfolders == "true"
        new = [p for p in disk.videos_in(paths, subfolders=subfolders) if p not in known]
        self.rows += [Row(p) for p in new]
        self.redraw()
        self.say(f"{len(new)} files added; {len(self.rows)} in the list.")

    def add_files(self) -> None:
        names, _ = QFileDialog.getOpenFileNames(self, "Add files")
        self.add([Path(n) for n in names])

    def add_folder(self) -> None:
        if folder := QFileDialog.getExistingDirectory(self, "Add folder"):
            self.add([Path(folder)])

    @override
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        self.add([Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()])

    def clear(self) -> None:
        if not self.busy:
            self.rows = []
            self.redraw()

    def remove(self) -> None:
        if not self.busy:
            chosen = {id(r) for r in self.selected()}
            self.rows = [r for r in self.rows if id(r) not in chosen]
            self.redraw()

    def selected(self) -> list[Row]:
        return [self.rows[i] for i in sorted({i.row() for i in self.table.selectedIndexes()})]

    def redraw(self, only: int | None = None) -> None:
        self.table.setRowCount(len(self.rows))
        for index in range(len(self.rows)) if only is None else [only]:
            row = self.rows[index]
            size = row.path.stat().st_size if row.path.is_file() else 0
            values = (row.path.name, str(row.path.parent), *rows.describe(row), rows.size(size))
            for column, value in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(value))

    def apply(self, value: object) -> None:
        """A job's progress: bytes read, or a row's new state."""
        match value:
            case Reading(index=index, done=done, total=total):
                self.progress.setValue(int(100 * done / total) if total else 100)
                self.say(f"Reading {self.rows[index].path.name}")
            case Changed(index=index, state=state, path=path):
                self.rows[index].state = state
                self.rows[index].path = path or self.rows[index].path
                self.redraw(index)

    # ------------------------------------------------------------ jobs

    def client(self) -> Client | None:
        key = self.keys.load()
        if self.settings.server and key:
            return Client(self.settings.server, key)
        self.say("Set the server address and API key in Settings first.")
        return None

    def run[T](
        self, work: Callable[[Callable[[object], None]], T], then: Callable[[T], None]
    ) -> None:
        """Run one job in the background; ``then`` gets its result unless it failed."""
        if self.busy:
            self.say("Wait for the current job, or stop it.")
            return
        self.busy = True
        self.stop.clear()

        def done(result: T | None, error: str) -> None:
            self.busy = False
            self.progress.reset()
            if error or result is None:
                self.say(f"That did not finish: {error}")
            else:
                then(result)

        start(work, done, self.apply)

    def open_settings(self) -> None:
        SettingsDialog(self.settings, self.keys, self).exec()

    def collect(self) -> None:
        if (client := self.client()) is None:
            return
        reader = rows.Reader(self.settings.ffprobe, self.cache, self.stop.is_set)
        listed = list(enumerate(self.rows))
        todo = [(i, r.path) for i, r in listed if isinstance(r.state, Waiting | Failed)]
        unreported = [(i, r.state) for i, r in listed if isinstance(r.state, Unreported)]
        origin = self.origin.text()

        def work(emit: Callable[[object], None]) -> int:
            for index, pending in unreported:
                emit(Changed(index, rows.send(client, pending)))
            rows.collect(client, todo, origin, reader, emit)
            return len(todo)

        self.run(work, lambda n: self.say(f"Collecting done: {n} files went through."))

    def saved(self, *, everything: bool) -> list[tuple[int, Saved]]:
        chosen = {id(r) for r in (self.rows if everything else self.selected())}
        return [
            (i, r.state)
            for i, r in enumerate(self.rows)
            if id(r) in chosen and isinstance(r.state, Saved)
        ]

    def refresh(self) -> None:
        self._refresh(lambda n: self.say(f"{n} files are up to date with the catalog."))

    def _refresh(self, then: Callable[[int], None]) -> None:
        if (client := self.client()) is None:
            return
        saved = self.saved(everything=True)

        def work(emit: Callable[[object], None]) -> int:
            rows.refresh(client, saved, emit)
            return len(saved)

        self.run(work, then)

    def rename(self) -> None:
        if (client := self.client()) is None:
            return
        chosen = [(i, self.rows[i].path, s) for i, s in self.saved(everything=False)]
        if not chosen:
            self.say("Select collected files to rename.")
            return
        plan = partial(rows.plan, client)  # A comprehension below loses the check above.

        def work(_: Callable[[object], None]) -> list[RenamePlan]:
            return [plan(path, saved) for _, path, saved in chosen]

        def review(plans: list[RenamePlan]) -> None:
            names = [(c[1].name, proposal) for c, proposal in zip(chosen, plans, strict=True)]
            dialog = RenameDialog(names, self)
            if dialog.exec():
                ready = [(chosen[i], plans[i]) for i in dialog.chosen()]
                self._rename(
                    client, [(*c, p.new_filename) for c, p in ready if isinstance(p, RenameReady)]
                )

        self.run(work, review)

    def _rename(self, client: Client, todo: list[tuple[int, Path, Saved, str]]) -> None:
        def work(emit: Callable[[object], None]) -> int:
            for index, path, saved, name in todo:
                emit(rows.rename(client, index, path, saved, name))
            return len(todo)

        self.run(work, lambda n: self.say(f"{n} renames done; see the Status column."))

    def restore(self) -> None:
        chosen = self.saved(everything=False)
        if len(chosen) != 1:
            self.say("Select one collected file to give it back an earlier name.")
            return
        if (client := self.client()) is None:
            return
        index, saved = chosen[0]
        files = client.files  # A comprehension below loses the check above.

        def work(_: Callable[[object], None]) -> list[str]:
            return [name for info in files([saved.entry.file_id]) for name in info.restorable]

        def ask(names: list[str]) -> None:
            name, ok = QInputDialog.getItem(
                self, "Restore name", "Earlier name:", names, current=0, editable=False
            )
            if ok and names:
                self._rename(client, [(index, self.rows[index].path, saved, name)])

        self.run(work, ask)

    def trash(self) -> None:
        self._refresh(lambda _: self._trash())

    def _trash(self) -> None:
        rejected = [r for r in self.rows if rows.rejected(r)]
        if not rejected:
            self.say("No file in the list is rejected in the catalog.")
            return
        question = f"Move {len(rejected)} rejected files to the trash?"
        if QMessageBox.question(self, "Trash rejected", question) != QMessageBox.StandardButton.Yes:
            return
        moved = [r for r in rejected if _to_trash(r)]
        self.rows = [r for r in self.rows if r not in moved]
        self.redraw()
        self.say(f"{len(moved)} of {len(rejected)} moved to the trash; changed files stay.")

    # ------------------------------------------------------------ catalog and links

    def _each(self, action: Callable[[Row], None]) -> None:
        for row in self.selected():
            action(row)

    def copy_paths(self) -> None:
        QGuiApplication.clipboard().setText("\n".join(str(r.path) for r in self.selected()))

    def open_in_catalog(self) -> None:
        for _, saved in self.saved(everything=False):
            QDesktopServices.openUrl(QUrl(f"{self.settings.server}/files/{saved.entry.file_id}"))

    def compare_selected(self) -> None:
        chosen = self.selected()
        if len(chosen) == 2:
            self.compare(chosen[0].path, chosen[1].path)
        else:
            self.say("Select two files to compare.")

    def compare(self, left: Path, right: Path) -> None:
        settings = self.settings
        try:
            process = launch(viewer_command(settings.viewer, settings.arguments, left, right))
        except (OSError, ValueError) as error:
            self.say(f"The viewer could not start: {error}. Check it in Settings.")
            return

        def check() -> None:
            if process.poll():
                self.say(f"The viewer stopped with code {process.returncode}; see Settings.")

        QTimer.singleShot(3000, self, check)

    def open_link(self, text: str) -> None:
        self.raise_()
        self.activateWindow()
        match links.parse(text):
            case links.Compare(left=left, right=right):
                self.locate([left, right], lambda paths: self.compare(*paths))
            case links.Play(file=file):
                self.locate([file], lambda paths: self.play(paths[0]))
            case None:
                self.say("That link was not understood, so nothing was done.")

    def play(self, path: Path) -> None:
        if path.suffix.lower() not in VIDEO_EXTENSIONS:  # What opens other types may run them.
            self.say(f"{path.name} is not a video file, so it was not opened.")
        else:
            _open(path)

    def locate(self, ids: list[int], use: Callable[[list[Path]], None]) -> None:
        """Local copies of catalog files: in the list first, then in the library folders."""
        listed = {s.entry.file_id: self.rows[i].path for i, s in self.saved(everything=True)}
        missing = [i for i in ids if i not in listed]
        client = self.client() if missing else None
        if missing and client is None:
            return
        folders, cache, stop = self.settings.library, self.cache, self.stop.is_set

        def work(_: Callable[[object], None]) -> dict[int, list[disk.Copy]]:
            infos = client.files(missing) if client else []
            return disk.search(infos, folders, cache, stop)[0]

        def pick(found: dict[int, list[disk.Copy]]) -> None:
            paths = [listed.get(i) or self._choose(i, found.get(i, [])) for i in ids]
            if all(paths):
                use([p for p in paths if p])

        self.run(work, pick)

    def _choose(self, file_id: int, copies: list[disk.Copy]) -> Path | None:
        if not copies:
            self.say(f"No copy of #{file_id} was found in the library folders (see Settings).")
            return None
        if copies[0].confirmed or len(copies) == 1:
            return copies[0].path
        names = [str(c.path) for c in copies]
        name, ok = QInputDialog.getItem(self, "Which copy?", f"#{file_id}:", names, editable=False)
        return Path(name) if ok else None


def _to_trash(row: Row) -> bool:
    """Only the very file that was collected goes, never one changed since."""
    fresh = isinstance(row.state, Saved) and row.state.local.snapshot.matches(row.path)
    return fresh and QFile(str(row.path)).moveToTrash()


def _open(path: Path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
