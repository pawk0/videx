"""Main collector window: select files, collect, review, rename, trash rejected files and
duplicate copies."""

import threading
import webbrowser
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import override

from pydantic import ValidationError
from PySide6.QtCore import (
    QItemSelection,
    QItemSelectionModel,
    QPoint,
    QSettings,
    QStringListModel,
    Qt,
    QTimer,
)
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDragEnterEvent,
    QDropEvent,
    QGuiApplication,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QCompleter,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from videx_collector.batch import (
    Batch,
    BatchProgress,
    Collected,
    FileChecking,
    FileStarted,
    Refreshed,
    collect_batch,
    refresh,
    retry,
)
from videx_collector.cache import HashCache
from videx_collector.client import VidexClient
from videx_collector.collecting import (
    CollectedFile,
    Selection,
    needs_read_note,
    select,
)
from videx_collector.credentials import KeyStore
from videx_collector.renaming import RenameItem
from videx_collector.trashing import (
    RejectedCheck,
    Trash,
    Trashed,
    find_rejected,
    trash_all,
    trash_duplicates,
)
from videx_collector.ui import tasks
from videx_collector.ui.connection import ServerStatus
from videx_collector.ui.desktop import (
    TRASH_NAME,
    VIDEO_FILE_FILTER,
    reveal_in_file_manager,
    system_trash,
)
from videx_collector.ui.dialogs import RenameDialog, ReviewDialog, SettingsDialog
from videx_collector.ui.local_copies import LocalCopies
from videx_collector.ui.rows import COLUMNS, STATE_LABELS, SortItem, row_cells
from videx_collector.ui.settings import Settings
from videx_collector.ui.text import (
    adding_message,
    counted,
    duplicate_line,
    first_few,
    format_bytes,
    format_duration,
    list_size,
)
from videx_contracts.api.previews import CollectionOrigin, Resolution
from videx_contracts.common import OriginInput

ORIGIN_KIND_LABELS = {"website": "Website name", "url": "Web URL", "magnet": "Magnet link"}
RECENT_ORIGINS_LIMIT = 20
ITEM_INDEX_ROLE = Qt.ItemDataRole.UserRole
# How long closing waits for running work to stop: longer than the HTTP timeout, so an in-flight
# save can finish.
STOP_WAIT_MS = 35_000
CONFIRM_LIST_LIMIT = 15
# Results that arrive together (a whole group of saves) are drawn together, at most this often.
ROW_REDRAW_MS = 100


class MainWindow(QMainWindow):
    """Widgets and task wiring. The file list and its rules live in ``Batch``; background
    work only ever sees copies or plain values, and results are applied on this thread."""

    def __init__(
        self,
        keys: KeyStore | None = None,
        settings: QSettings | None = None,
        trash: Trash = system_trash,
        cache: HashCache | None = None,
    ) -> None:
        super().__init__()
        self.trash = trash
        self.cache = cache
        self.setWindowTitle("Videx Collector")
        self.setAcceptDrops(True)
        self.settings = Settings(settings or QSettings("Videx", "Collector"))
        self.keys = keys or KeyStore()
        self.batch = Batch()
        self.running = False
        self.saving = False  # Whether the running work may be saving files to the catalog.
        self.cancel_event = threading.Event()
        # Set once closing was confirmed while work ran. The window then closes when that work
        # ends, or when the timer does, unless a save is left unconfirmed and the user stays.
        self.stopping = False
        self.stop_timer = QTimer(self)
        self.stop_timer.setSingleShot(True)
        self.stop_timer.setInterval(STOP_WAIT_MS)
        self.stop_timer.timeout.connect(self._finish_closing)
        self.current_file = ""
        # Selections still to add, each with whether to include subfolders, and what stops the
        # one being looked through; None when none is.
        self.to_add: deque[tuple[list[Path], bool]] = deque()
        self.adding: threading.Event | None = None
        self.copies = LocalCopies(self, self.settings, self.batch, cache, self.client)
        # Items whose rows are out of date; ``_redraw_changed`` draws them in one pass.
        self.changed: list[CollectedFile] = []
        self.redraw_timer = QTimer(self)
        self.redraw_timer.setSingleShot(True)
        self.redraw_timer.setInterval(ROW_REDRAW_MS)
        self.redraw_timer.timeout.connect(self._redraw_changed)

        self.server_label = QLabel()
        self.server_status = ServerStatus(self.settings, self.keys)
        settings_button = QPushButton("Settings…")
        settings_button.clicked.connect(self.open_settings)
        self.add_files_button = QPushButton("Add files…")
        self.add_files_button.clicked.connect(self.add_files)
        self.add_folder_button = QPushButton("Add folder…")
        self.add_folder_button.clicked.connect(self.add_folder)
        self.subfolders = QCheckBox("Include subfolders")
        self.subfolders.setChecked(self.settings.include_subfolders)
        self.subfolders.toggled.connect(self._save_subfolders)
        self.clear_button = QPushButton("Clear")
        self.clear_button.clicked.connect(self.clear)
        self.origin_kind = QComboBox()
        for kind, label in ORIGIN_KIND_LABELS.items():
            self.origin_kind.addItem(label, kind)
        saved_kind = self.origin_kind.findData(self.settings.origin_kind)
        if saved_kind >= 0:
            self.origin_kind.setCurrentIndex(saved_kind)
        self.origin_kind.currentIndexChanged.connect(self._save_origin_kind)
        self.origin_value = QLineEdit()
        self.origin_value.setPlaceholderText("Origin (optional): website name, URL, or magnet link")
        self.recent_origins = QStringListModel(
            self.settings.recent_origins[:RECENT_ORIGINS_LIMIT], self
        )
        completer = QCompleter(self.recent_origins, self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.origin_value.setCompleter(completer)
        self.origin_label = QLineEdit()
        self.origin_label.setPlaceholderText("Label (optional)")
        self.origin_filenames = QCheckBox("Filenames came from this origin")
        self.origin_filenames.setChecked(True)
        self.origin_filenames.setToolTip(
            "Record each file's current name as a name encountered at this origin."
        )
        origin_tip = (
            "Attached to every file saved by the next Collect, then cleared. Leave empty for none."
        )
        for widget in (self.origin_kind, self.origin_value, self.origin_label):
            widget.setToolTip(origin_tip)
        self.collect_button = QPushButton("Collect")
        self.collect_button.clicked.connect(lambda: self.collect())  # Not ``checked``.
        self.reread = QCheckBox("Re-read known files")
        self.reread.setToolTip(
            "Hash and inspect every file again, even those unchanged since they were last "
            "collected on this computer. Use it to check files for silent changes."
        )
        self.reread.setVisible(cache is not None)
        self.read_outdated = QCheckBox("Read files with outdated checks")
        self.read_outdated.setToolTip(
            "Read the known files whose detected-issue checks ran under an older version of "
            "this collector, so the checks that need a full read run again. Other known files "
            "are not read again."
        )
        self.read_outdated.setChecked(self.settings.read_outdated)
        self.read_outdated.toggled.connect(self._save_read_outdated)
        self.read_outdated.setVisible(cache is not None)
        # Re-reading every file covers the outdated ones too.
        self.reread.toggled.connect(self.read_outdated.setDisabled)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setToolTip("Stop now. Files not saved yet stay queued.")
        self.cancel_button.clicked.connect(self.cancel)
        self.cancel_button.setVisible(False)
        self.retry_button = QPushButton("Retry / review")
        self.retry_button.clicked.connect(self.retry_selected)
        self.rename_button = QPushButton("Rename…")
        self.rename_button.clicked.connect(self.rename_selected)
        self.restore_button = QPushButton("Restore name…")
        self.restore_button.clicked.connect(self.restore_selected)
        self.trash_button = QPushButton("Trash rejected…")
        self.trash_button.setToolTip(
            f"Move the selected files (or all, if none are selected) that the catalog marks as "
            f"rejected to the {TRASH_NAME}. The catalog keeps their records."
        )
        self.trash_button.clicked.connect(self.trash_rejected)
        self.duplicates_button = QPushButton("Trash duplicates…")
        self.duplicates_button.setToolTip(
            f"Move collected files whose exact bytes another collected file in the list has to "
            f"the {TRASH_NAME}, keeping one copy of each. With files selected, only those are "
            "moved, and an identical file that is not selected is the one kept. The catalog "
            "keeps every name and origin they were collected with."
        )
        self.duplicates_button.clicked.connect(self.trash_duplicates)
        self.refresh_button = QPushButton("Refresh status")
        self.refresh_button.setToolTip(
            "Ask the catalog again about collected files, without reading them again."
        )
        self.refresh_button.clicked.connect(self.refresh_status)
        self.open_button = QPushButton("Open in catalog")
        self.open_button.clicked.connect(self.open_in_catalog)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        header.setSortIndicatorClearable(True)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)  # Start in the order added.
        self.table.setSortingEnabled(True)
        header.sortIndicatorChanged.connect(self._sort_changed)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._header_menu)
        self.table.cellDoubleClicked.connect(self._open_cell)
        self.remove_action = QAction("Remove from list", self.table)
        self.remove_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Delete))
        self.remove_action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        self.remove_action.triggered.connect(self.remove_selected)
        self.table.addAction(self.remove_action)
        self.unselect_action = QAction("Unselect all", self)
        self.unselect_action.setShortcut(QKeySequence(Qt.Key.Key_Escape))
        self.unselect_action.triggered.connect(self.unselect_all)
        self.addAction(self.unselect_action)
        self.auto_size_columns = True
        header_state = self.settings.table_header
        if header_state is not None and header.restoreState(header_state):
            self.auto_size_columns = False
        # Shown over the empty list, so a new window says how to start.
        self.placeholder = QLabel(
            "Drop video files or folders here, or use Add files… or Add folder… above.\n\n"
            "A folder adds the videos directly inside it; tick Include subfolders "
            "to add those in its subfolders too."
        )
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder.setWordWrap(True)
        self.placeholder.setEnabled(False)  # Drawn in the theme's muted text color.
        self.placeholder.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        placeholder_layout = QVBoxLayout(self.table.viewport())
        placeholder_layout.setContentsMargins(40, 20, 40, 20)
        placeholder_layout.addWidget(self.placeholder)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setVisible(False)
        self.status = QLabel()
        self.status.setWordWrap(True)

        top = QHBoxLayout()
        top.addWidget(self.server_label)
        top.addWidget(self.server_status, 1)
        top.addWidget(settings_button)
        selection = QHBoxLayout()
        for widget in (
            self.add_files_button,
            self.add_folder_button,
            self.subfolders,
            self.clear_button,
        ):
            selection.addWidget(widget)
        selection.addStretch(1)
        selection.addWidget(self.read_outdated)
        selection.addWidget(self.reread)
        selection.addWidget(self.collect_button)
        selection.addWidget(self.cancel_button)
        origin = QHBoxLayout()
        origin.addWidget(QLabel("Origin:"))
        origin.addWidget(self.origin_kind)
        origin.addWidget(self.origin_value, 3)
        origin.addWidget(self.origin_label, 1)
        origin.addWidget(self.origin_filenames)
        actions = QHBoxLayout()
        for widget in (
            self.retry_button,
            self.rename_button,
            self.restore_button,
            self.trash_button,
            self.duplicates_button,
            self.refresh_button,
            self.open_button,
        ):
            actions.addWidget(widget)
        actions.addStretch(1)
        layout = QVBoxLayout()
        layout.addLayout(top)
        layout.addLayout(selection)
        layout.addLayout(origin)
        layout.addWidget(self.table, 1)
        layout.addLayout(actions)
        layout.addWidget(self.progress)
        layout.addWidget(self.status)
        # Comparing and playing report here, so collection progress does not overwrite them.
        copies_row = QHBoxLayout()
        copies_row.addWidget(self.copies.status, 1)
        copies_row.addWidget(self.copies.stop_button)
        layout.addLayout(copies_row)
        self.content = QWidget()
        self.content.setLayout(layout)
        self.setCentralWidget(self.content)
        geometry = self.settings.window_geometry
        if geometry is None or not self.restoreGeometry(geometry):
            self.resize(1100, 620)
        self._update_server_label()
        self.server_status.start()

    @property
    def items(self) -> list[CollectedFile]:
        return self.batch.items

    # ------------------------------------------------------------ configuration

    def _save_subfolders(self, checked: bool) -> None:
        self.settings.include_subfolders = checked

    def _save_read_outdated(self, checked: bool) -> None:
        self.settings.read_outdated = checked

    def _save_origin_kind(self, _index: int) -> None:
        self.settings.origin_kind = str(self.origin_kind.currentData())

    def remember_origin(self, value: str) -> None:
        recent = [value, *(v for v in self.recent_origins.stringList() if v != value)]
        recent = recent[:RECENT_ORIGINS_LIMIT]
        self.recent_origins.setStringList(recent)
        self.settings.recent_origins = recent

    def _update_server_label(self) -> None:
        key = (
            "key saved"
            if self.keys.persistent and self.keys.load()
            else ("key for this session only" if self.keys.load() else "no API key")
        )
        self.server_label.setText(f"Server: {self.settings.server_url or 'not configured'} · {key}")

    def open_settings(self) -> None:
        dialog = SettingsDialog(
            self,
            self.settings.server_url,
            self.settings.ffprobe or "",
            self.keys,
            self.settings.compare,
        )
        if dialog.exec():
            self.settings.server_url = dialog.url.text().strip()
            self.settings.ffprobe = dialog.ffprobe.text().strip()
            self.settings.compare = dialog.compare_settings()
        self._update_server_label()
        self.server_status.check_new_settings()

    def client(self) -> VidexClient | None:
        """A client for the server in the settings, or None after saying what is missing."""
        url, key = self.settings.server_url, self.keys.load()
        if not url or not key:
            QMessageBox.information(
                self, "Videx", "Set the server URL and API key in Settings first."
            )
            return None
        try:
            return VidexClient(url, key, batch_limit=self.server_status.batch_limit)
        except ValueError as exc:
            QMessageBox.warning(self, "Videx", str(exc))
            return None

    # ------------------------------------------------------------ closing

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.stop_timer.isActive() or not (self.stopping or self._may_close()):
            event.ignore()
            return
        self._drop_adding()
        self.copies.close()
        self.server_status.stop()
        self.settings.window_geometry = self.saveGeometry()
        self.settings.table_header = self.table.horizontalHeader().saveState()
        super().closeEvent(event)

    def _may_close(self) -> bool:
        """Whether the window can close now, asking first when that would lose something.

        When work has to stop first, this starts stopping it, and the window closes later."""
        if self.running:
            answer = QMessageBox.question(
                self,
                "Videx",
                "Work is still running. Stop it and close? Files not saved yet stay unsaved.",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False
            if self.running:  # Else it ended while the question was open.
                self._stop_and_close()
                return False
        return self._may_forget(self.items, "Closing", "Close")

    def _stop_and_close(self) -> None:
        """Cancel the running work and close the window once it ends, without blocking the UI
        thread. Until then the window takes no input, so nothing else can start."""
        self.stopping = True
        self.cancel()
        self._drop_adding()
        self.copies.stop_lookup()
        self.setAcceptDrops(False)
        self.content.setEnabled(False)
        self.status.setText("Stopping…")
        self.stop_timer.start()

    def _finish_closing(self) -> None:
        """Close now that the work has ended or had its time, asking first when a save is not
        confirmed. Staying open gives the window back, with the unconfirmed files in its list."""
        self.stop_timer.stop()
        if self.running and self.saving:
            leave = self._confirm(
                "The work has not stopped yet, so a save in progress may not be confirmed. "
                "Closing forgets this, so collecting again may be needed. Close anyway?"
            )
        else:
            leave = self._may_forget(self.items, "Closing", "Close")
        if leave:
            self.close()
            return
        self.stopping = False
        self.setAcceptDrops(True)
        self.content.setEnabled(True)
        self.cancel()  # Says so in the status line while the work is still ending.

    def _work_ended(self) -> None:
        """Close if that was only waiting for the work; call once its results are applied."""
        if self.stop_timer.isActive():
            self._finish_closing()

    def _confirm(self, question: str) -> bool:
        """Ask a yes-or-no question, which a minimized window would hide."""
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        answer = QMessageBox.question(self, "Videx", question)
        return answer == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------------ selection

    @override
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        self.add_paths(paths)
        event.acceptProposedAction()

    def add_files(self) -> None:
        names, _ = QFileDialog.getOpenFileNames(
            self, "Select video files", self.settings.last_folder, VIDEO_FILE_FILTER
        )
        if names:
            self.settings.last_folder = str(Path(names[0]).parent)
        self.add_paths([Path(n) for n in names])

    def add_folder(self) -> None:
        name = QFileDialog.getExistingDirectory(self, "Select a folder", self.settings.last_folder)
        if name:
            self.settings.last_folder = name
            self.add_paths([Path(name)])

    def add_paths(self, paths: list[Path]) -> None:
        """Add files to the list, also while work runs: they wait for the next Collect.

        They are looked through on a worker thread, one selection at a time, so that they are
        listed in the order they were added. Collect waits until all are listed."""
        if not paths:
            return
        self.to_add.append((paths, self.subfolders.isChecked()))
        if self.adding is None:
            self.status.setText("Looking for files to add…")
            self._add_next()

    def _add_next(self) -> None:
        """Look through the next selection waiting in ``to_add``, if any."""
        self.adding = None
        if self.to_add:
            paths, include_subfolders = self.to_add.popleft()
            adding = self.adding = threading.Event()

            def finished(selection: Selection) -> None:
                if self.adding is adding:  # Else the list was cleared, or the window closed.
                    self._add(selection)
                    self._add_next()

            def failed(error: str) -> None:
                if self.adding is adding:
                    self.status.setText(f"Could not add the files: {error}")
                    self._add_next()

            tasks.start(
                lambda _: select(paths, include_subfolders, adding.is_set), finished, failed
            )
        self._enable_collect()

    def _add(self, selection: Selection) -> None:
        added = self.batch.add(selection)
        self._draw_added()
        message = adding_message(added, len(self.items))
        if self.running:
            message += " They are collected by the next Collect."
        if self.to_add:
            message += " Looking for more files to add…"
        self.status.setText(message)

    def _drop_adding(self) -> None:
        """Stop looking for files to add, and add none of those still waiting."""
        self.to_add.clear()
        if self.adding is not None:
            self.adding.set()
            self.adding = None
        self._enable_collect()

    def _enable_collect(self) -> None:
        self.collect_button.setEnabled(not self.running and self.adding is None)

    def _may_forget(self, items: list[CollectedFile], doing: str, verb: str) -> bool:
        """Whether dropping ``items`` from the list is fine: asks first when any has a save
        the server has not confirmed, since only the list remembers to retry it."""
        unconfirmed = sum(1 for item in items if item.state == "uncertain")
        if not unconfirmed:
            return True
        return self._confirm(
            f"The server has not confirmed saving {counted(unconfirmed, 'file')}. {doing} "
            f"forgets this, so collecting again may be needed. {verb} anyway?"
        )

    def clear(self) -> None:
        if self.running or not self._may_forget(self.items, "Clearing the list", "Clear"):
            return
        self._drop_adding()
        self.batch.clear()
        self.status.setText("The list is empty.")
        self.refresh_table()

    def remove_selected(self) -> None:
        if self.running:
            return
        selected = self.selected_items()
        if not selected or not self._may_forget(selected, "Removing files from the list", "Remove"):
            return
        self.batch.remove(selected)
        self.status.setText(f"Removed {len(selected)}; {list_size(len(self.items))}.")
        self.refresh_table()

    # ------------------------------------------------------------ table

    def refresh_table(self, selected: Iterable[CollectedFile] = ()) -> None:
        """Draw the table anew with only ``selected`` selected, after files left the list;
        otherwise see ``redraw_rows``.

        Qt keeps the selection on the same row numbers, which are other files' rows by now."""
        self.changed.clear()  # Every row is drawn again.
        self.redraw_timer.stop()
        self.table.clearSelection()
        self._draw_rows(0)
        self.select_items(selected)

    def select_items(self, items: Iterable[CollectedFile]) -> None:
        """Add the rows of those ``items`` that are listed to the selection."""
        wanted = {id(item) for item in items}
        if not wanted:
            return
        model = self.table.model()
        rows = QItemSelection()
        for row in range(self.table.rowCount()):
            if id(self._item_at(row)) in wanted:
                index = model.index(row, 0)
                rows.select(index, index)
        flags = QItemSelectionModel.SelectionFlag
        self.table.selectionModel().select(rows, flags.Select | flags.Rows)

    def unselect_all(self) -> None:
        """Unselect every row, unless Esc was pressed while typing in a text field."""
        if not isinstance(self.focusWidget(), QLineEdit):
            self.table.clearSelection()

    def redraw_rows(self) -> None:
        """Draw every item again in the row it is in, while the list keeps the same files.

        ``refresh_table`` fills the rows in list order, which in a sorted table moves the
        selection to other files."""
        self.changed = list(self.items)
        self._redraw_changed()

    def _draw_added(self) -> None:
        """Draw only the items added at the end of the list. The rows already there keep their
        cells, so a selection made while files were looked for stays on its files."""
        self._draw_rows(self.table.rowCount())

    def _draw_rows(self, first: int) -> None:
        """Draw the items from index ``first`` on in the rows from ``first`` on."""
        self.table.setSortingEnabled(False)  # Rows would move while they are filled.
        self.table.setRowCount(len(self.items))
        for index in range(first, len(self.items)):
            self._fill_row(index, index, self.items[index])
        self.table.setSortingEnabled(True)  # Re-applies the current sort, if any.
        self.placeholder.setVisible(not self.items)
        if self.auto_size_columns:
            self.table.resizeColumnsToContents()

    def redraw_later(self, item: CollectedFile) -> None:
        """Draw ``item``'s row again soon, together with other rows changed meanwhile.

        A group of saves reports up to ``MAX_BATCH_ITEMS`` results at once; drawing the whole
        table for each of them kept the window from scrolling until all were drawn."""
        self.changed.append(item)
        if not self.redraw_timer.isActive():
            self.redraw_timer.start()

    def _redraw_changed(self) -> None:
        """Draw the rows of the items given to ``redraw_later`` since the last redraw."""
        self.redraw_timer.stop()
        pending = self.changed  # Keeps the items, so the ids below stay theirs.
        self.changed = []
        wanted = {id(item) for item in pending}
        if not wanted:
            return
        self.table.setSortingEnabled(False)
        for row in range(self.table.rowCount()):
            cell = self.table.item(row, 0)
            index = None if cell is None else cell.data(ITEM_INDEX_ROLE)
            if isinstance(index, int) and 0 <= index < len(self.items):
                item = self.items[index]
                if id(item) in wanted:
                    self._fill_row(row, index, item)
        self.table.setSortingEnabled(True)
        if self.auto_size_columns:
            self.table.resizeColumnsToContents()

    def _fill_row(self, row: int, index: int, item: CollectedFile) -> None:
        """Put ``item`` (``self.items[index]``) in table row ``row``; sorting must be off."""
        cells = row_cells(item)
        cells[0].setData(ITEM_INDEX_ROLE, index)
        for col, cell in enumerate(cells):
            self.table.setItem(row, col, cell)

    def _sort_changed(self, section: int) -> None:
        """Put the rows back in list order, which is the collecting order, when the sort is
        cleared; Qt leaves them as they were last sorted.

        The table's own sort moves them, so the selection stays on its files."""
        if section != -1:
            return
        cells = [self.table.item(row, 0) for row in range(self.table.rowCount())]
        names = [cell for cell in cells if isinstance(cell, SortItem)]
        keys = [cell.key for cell in names]
        for cell in names:
            cell.key = (cell.data(ITEM_INDEX_ROLE), "")
        self.table.model().sort(0, Qt.SortOrder.AscendingOrder)  # Leaves the arrow cleared.
        for cell, key in zip(names, keys, strict=True):
            cell.key = key

    def _item_at(self, row: int) -> CollectedFile | None:
        cell = self.table.item(row, 0)
        if cell is None:
            return None
        index = cell.data(ITEM_INDEX_ROLE)
        if isinstance(index, int) and 0 <= index < len(self.items):
            return self.items[index]
        return None

    def selected_items(self) -> list[CollectedFile]:
        rows = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        return [item for r in rows if (item := self._item_at(r)) is not None]

    def _context_menu(self, pos: QPoint) -> None:
        selected = self.selected_items()
        if not selected:
            return
        first = selected[0]
        menu = QMenu(self)
        open_action = menu.addAction("Open in catalog")
        open_action.setEnabled(bool(self.settings.server_url) and first.catalog_file_id is not None)
        open_action.triggered.connect(lambda: self._open_item(first))
        reveal = menu.addAction("Show in folder")
        reveal.triggered.connect(lambda: reveal_in_file_manager(first.path))
        compare = menu.addAction("Compare side by side")
        compare.setEnabled(len(selected) == 2)
        compare.setToolTip("Open the two selected files in the comparison viewer.")
        compare.triggered.connect(self.compare_selected)
        play = menu.addAction("Play")
        play.setEnabled(len(selected) == 1)
        play.setToolTip("Open the selected file in the default video player.")
        play.triggered.connect(lambda: self.copies.play_path(first.path))
        menu.addSeparator()
        copy_path = menu.addAction("Copy path")
        copy_path.triggered.connect(lambda: self._copy([str(i.path) for i in selected]))
        hashes = [i.hashed.fingerprint.full_hash for i in selected if i.hashed is not None]
        copy_hash = menu.addAction("Copy hash")
        copy_hash.setEnabled(bool(hashes))
        copy_hash.triggered.connect(lambda: self._copy(hashes))
        menu.addSeparator()
        retry = menu.addAction("Retry / review")
        retry.setEnabled(not self.running and len(selected) == 1 and first.retryable)
        retry.triggered.connect(self.retry_selected)
        read_again = menu.addAction("Read again")
        read_again.setEnabled(not self.running and any(i.can_read_again for i in selected))
        read_again.setToolTip(
            "Read the selected files again and collect them, to run the detected-issue checks "
            "that need a full read."
        )
        read_again.triggered.connect(self.read_again_selected)
        rename = menu.addAction("Rename…")
        rename.setEnabled(not self.running and any(i.saved_record for i in selected))
        rename.triggered.connect(self.rename_selected)
        trash = menu.addAction(f"Move to {TRASH_NAME} if rejected…")
        trash.setEnabled(not self.running and any(i.saved_record for i in selected))
        trash.triggered.connect(self.trash_rejected)
        duplicates = menu.addAction(f"Move to {TRASH_NAME} if duplicate…")
        duplicates.setEnabled(not self.running and any(i.saved_record for i in selected))
        duplicates.setToolTip("Move the selected files that another listed file duplicates.")
        duplicates.triggered.connect(self.trash_duplicates)
        menu.addSeparator()
        self.remove_action.setEnabled(not self.running)
        menu.addAction(self.remove_action)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _header_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        fit = menu.addAction("Resize all columns to fit")
        fit.triggered.connect(self.fit_columns)
        menu.exec(self.table.horizontalHeader().mapToGlobal(pos))

    def fit_columns(self) -> None:
        self.table.resizeColumnsToContents()

    def _copy(self, lines: list[str]) -> None:
        QGuiApplication.clipboard().setText("\n".join(lines))

    # ------------------------------------------------------------ background work

    def _busy(self, busy: bool, cancellable: bool = False, saving: bool = False) -> None:
        self.running = busy
        self.saving = saving
        for widget in (
            self.clear_button,
            self.reread,
            self.retry_button,
            self.rename_button,
            self.restore_button,
            self.trash_button,
            self.duplicates_button,
            self.refresh_button,
            self.origin_kind,
            self.origin_value,
            self.origin_label,
            self.origin_filenames,
        ):
            widget.setEnabled(not busy)
        self._enable_collect()
        self.read_outdated.setEnabled(not busy and not self.reread.isChecked())
        self.remove_action.setEnabled(not busy)
        self.cancel_button.setVisible(busy and cancellable)
        self.cancel_button.setEnabled(True)
        self.progress.setVisible(busy)
        if busy:
            self.cancel_event.clear()
            self.progress.setValue(0)

    def cancel(self) -> None:
        if self.running:
            self.cancel_event.set()
            self.cancel_button.setEnabled(False)
            self.status.setText("Cancelling…")

    def _summary(self) -> str:
        return ", ".join(f"{STATE_LABELS[k]}: {v}" for k, v in self.batch.counts().items())

    def _run[T](
        self,
        client: VidexClient,
        work: Callable[[VidexClient, tasks.Report], T],
        done: Callable[[T], None],
        stopped: str,
        *,
        progress: Callable[[object], None] | None = None,
        cancellable: bool = False,
        saving: bool = False,
    ) -> None:
        """Run ``work`` off the UI thread with ``client``, closing the client afterwards.

        The window is busy until it ends: then ``done`` gets the result, or the status line
        reads ``"{stopped}: {error}"``. Check ``self.cancel_event`` in ``done`` if cancellable.
        ``self.stopping`` says the window is about to close: ``done`` must not ask or start
        anything then. ``saving`` says the work may save files to the catalog.
        """
        self._busy(True, cancellable=cancellable, saving=saving)

        def run(report: tasks.Report) -> T:
            with client:
                return work(client, report)

        def finished(value: T) -> None:
            self._busy(False)
            if self.stopping:
                self.status.setText("Stopped.")  # Unless ``done`` says more.
            done(value)
            self._work_ended()

        def failed(error: str) -> None:
            self._busy(False)
            self.status.setText(f"{stopped}: {error}")
            self._work_ended()

        tasks.start(run, finished, failed, progress)

    # ------------------------------------------------------------ collection

    def batch_origins(self) -> list[CollectionOrigin]:
        """The origin entered for this batch; raises ValueError when it is invalid."""
        value = self.origin_value.text().strip()
        if not value:
            return []
        fields: dict[str, str] = {"kind": str(self.origin_kind.currentData()), "value": value}
        label = self.origin_label.text().strip()
        if label:
            fields["label"] = label  # Omitted, not null: keeps an existing association's label.
        try:
            origin = OriginInput.model_validate(fields)
        except ValidationError as exc:
            messages = "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())
            raise ValueError(messages) from exc
        return [
            CollectionOrigin(origin=origin, associate_filename=self.origin_filenames.isChecked())
        ]

    def read_again_selected(self) -> None:
        """Collect the selected files again, reading them even though the cache knows them."""
        fresh = self.batch.read_again(self.selected_items())
        if not fresh:
            return
        self.redraw_rows()
        self.collect(only=fresh)

    def collect(self, only: list[CollectedFile] | None = None) -> None:
        """Collect every row still to collect, or only the rows in ``only``."""
        targets, job = self.batch.collect_job(
            self.settings.ffprobe,
            [],
            self.cache,
            self.reread.isChecked(),
            only,
            self.read_outdated.isChecked(),
        )
        if not targets:
            self.status.setText("Nothing to collect.")
            return
        try:
            origins = self.batch_origins()
        except ValueError as exc:
            QMessageBox.warning(self, "Videx", f"The origin is not valid: {exc}")
            return
        client = self.client()
        if client is None:
            return
        if origins:
            self.remember_origin(origins[0].origin.value)
        job = replace(job, origins=origins)
        self.status.setText(f"Checking {counted(len(targets), 'file')}…")
        cancelled = self.cancel_event.is_set
        needing_read: list[CollectedFile] = []  # Sent with incomplete detected issues.

        def work(client: VidexClient, emit: tasks.Report) -> None:
            collect_batch(client, job, emit, cancelled)

        def progress(value: object) -> None:
            if isinstance(value, FileStarted):
                self.current_file = f"Collecting {value.index + 1} of {value.total}: {value.name}"
                self.status.setText(self.current_file)
            elif isinstance(value, FileChecking | BatchProgress):
                self._show_progress(value)
            elif isinstance(value, Collected):
                self.batch.replace(targets[value.index], value.item)
                self.redraw_later(value.item)
                if value.item.needs_read:
                    needing_read.append(value.item)

        def done(_: None) -> None:
            self._redraw_changed()
            note = needs_read_note(len(needing_read))

            def show(message: str) -> None:
                self.status.setText(f"{message.removesuffix('.')}. {note}" if note else message)

            if self.cancel_event.is_set():
                # The origin stays for the files left queued, collected by the next Collect.
                show("Cancelled. " + self._summary())
                return
            message = self._summary()
            if origins:
                # Belongs to this batch only: the next files may come from somewhere else.
                self.origin_value.clear()
                self.origin_label.clear()
                message += (
                    f". Origin {origins[0].origin.value} was attached to this batch and is "
                    "now cleared; recent origins are suggested as you type."
                )
            show(message)

        self._run(
            client,
            work,
            done,
            "Collection stopped",
            progress=progress,
            cancellable=True,
            saving=True,
        )

    def _show_progress(self, value: FileChecking | BatchProgress) -> None:
        if isinstance(value, FileChecking):
            if not self.cancel_event.is_set():
                self.status.setText(f"Checking {value.index + 1} of {value.total}…")
            return
        if value.total <= 0:
            return
        self.progress.setValue(min(1000, value.done * 1000 // value.total))
        parts = [
            self.current_file,
            f"{format_bytes(value.done)} of {format_bytes(value.total)}",
        ]
        if value.elapsed >= 1 and value.done > 0:
            rate = value.done / value.elapsed
            parts.append(f"{format_bytes(rate)}/s")
            parts.append(f"about {format_duration((value.total - value.done) / rate)} left")
        if not self.cancel_event.is_set():
            self.status.setText(" · ".join(parts))

    def retry_selected(self) -> None:
        selected = self.selected_items()
        if len(selected) != 1:
            QMessageBox.information(self, "Videx", "Select one file to retry or review.")
            return
        item = selected[0]
        if not item.retryable:
            QMessageBox.information(
                self, "Videx", "Only files that are unconfirmed or need review can be retried."
            )
            return
        resolutions: list[Resolution] | None = None
        if item.state == "review":
            dialog = ReviewDialog(self, item.path.name, item.conflicts)
            if not dialog.exec():
                return
            resolutions = dialog.resolutions()
        client = self.client()
        if client is None:
            return
        working = item.copy()  # The worker changes only its own copy.

        def finished(result: CollectedFile) -> None:
            self.batch.replace(item, result)
            self.redraw_rows()

        self._run(
            client,
            lambda c, _: retry(c, working, resolutions),
            finished,
            "Retry stopped",
            saving=True,
        )

    # ------------------------------------------------------------ catalog status

    def refresh_status(self) -> None:
        """Identify already-hashed files again, so catalog changes made in the browser show."""
        targets = self.batch.refresh_targets()
        if not targets:
            self.status.setText("Collect files first; only hashed files can be refreshed.")
            return
        client = self.client()
        if client is None:
            return
        cancelled = self.cancel_event.is_set

        def work(client: VidexClient, emit: tasks.Report) -> Refreshed:
            return refresh(client, targets, emit, cancelled)

        def progress(value: object) -> None:
            if isinstance(value, int):
                self.progress.setValue((value + 1) * 1000 // len(targets))
                self.status.setText(f"Refreshing {value + 1} of {len(targets)}…")

        def done(value: Refreshed) -> None:
            self.batch.apply_refresh(value)
            self.redraw_rows()
            message = f"Refreshed {len(value.results)} of {counted(len(targets), 'file')}."
            if value.errors:
                message += f" Failed: {first_few(value.errors)}"
            self.status.setText(message)

        self._run(client, work, done, "Refresh stopped", progress=progress, cancellable=True)

    # ------------------------------------------------------------ renaming

    def rename_selected(self) -> None:
        items = self.batch.rename_items(self.selected_items())
        if not items:
            QMessageBox.information(
                self, "Videx", "Collect files first; only saved files can be renamed."
            )
            return
        client = self.client()
        if client is None:
            return
        with client:
            self._run_renames(client, items)

    def restore_selected(self) -> None:
        selected = self.selected_items()
        items = self.batch.rename_items(selected, "restore") if len(selected) == 1 else []
        if len(items) != 1:
            QMessageBox.information(
                self, "Videx", "Select one saved file to restore a previous name."
            )
            return
        client = self.client()
        if client is None:
            return
        [item] = items
        file_id = item.file_id
        self.status.setText(f"Loading the previous names of {item.path.name}…")

        def work(client: VidexClient, _: tasks.Report) -> list[str] | str:
            """The names, or why they could not be loaded."""
            try:
                return client.restorable_filenames(file_id)
            except Exception as exc:  # noqa: BLE001 — any failure becomes a dialog, not a crash.
                return str(exc)

        def done(names: list[str] | str) -> None:
            if self.stopping:
                return
            self.status.setText("")
            if isinstance(names, str):
                QMessageBox.warning(self, "Videx", f"Could not load rename history: {names}")
                return
            self._restore_name(item, names)

        self._run(client, work, done, "Restoring stopped")

    def _restore_name(self, item: RenameItem, names: list[str]) -> None:
        """Ask which of the previous ``names`` to restore, then run the rename dialog for it."""
        names = [n for n in names if n != item.path.name]
        if not names:
            QMessageBox.information(
                self, "Videx", "This file has no other names in its rename history."
            )
            return
        name, ok = QInputDialog.getItem(self, "Restore name", "Previous filename:", names, 0, False)
        if not ok:
            return
        item.restore_filename = name
        client = self.client()  # The one that loaded the names is closed.
        if client is None:
            return
        with client:
            self._run_renames(client, [item])

    def _run_renames(self, client: VidexClient, items: list[RenameItem]) -> None:
        """Run the rename dialog, then follow the files it moved."""
        dialog = RenameDialog(self, client, items)
        dialog.exec()  # It refuses to close while work runs, so the client is free afterwards.
        self.batch.sync_renamed(dialog.items)
        self.redraw_rows()

    # ------------------------------------------------------------ trashing rejected files

    def trash_rejected(self) -> None:
        """Move files the catalog marks as rejected to the system trash, after confirmation."""
        candidates = self.batch.saved_files(self.selected_items())
        if not candidates:
            QMessageBox.information(
                self, "Videx", "Collect files first; only saved files can be checked."
            )
            return
        client = self.client()
        if client is None:
            return
        cancelled = self.cancel_event.is_set
        total = len(candidates)
        self.status.setText(f"Checking {counted(total, 'file')} in the catalog…")

        def progress(value: object) -> None:
            if isinstance(value, int):
                self.progress.setValue(value * 1000 // total)
                self.status.setText(f"Checking {value} of {total} in the catalog…")

        self._run(
            client,
            lambda c, emit: find_rejected(c, candidates, cancelled, emit),
            self.confirm_trash,
            "Check stopped",
            progress=progress,
            cancellable=True,
        )

    def confirm_trash(self, check: RejectedCheck) -> None:
        if self.stopping:
            return
        notes: list[str] = []
        if check.not_rejected:
            notes.append(f"{counted(check.not_rejected, 'file')} not rejected will stay.")
        if check.errors:
            notes.append(f"Could not check: {first_few(check.errors)}")
        if not check.rejected:
            self.status.setText(" ".join(["No rejected files to move.", *notes]))
            return
        names = [item.path.name for item in check.rejected[:CONFIRM_LIST_LIMIT]]
        if len(check.rejected) > CONFIRM_LIST_LIMIT:
            names.append(f"… and {len(check.rejected) - CONFIRM_LIST_LIMIT} more")
        size = format_bytes(sum(i.hashed.fingerprint.byte_size for i in check.rejected))
        answer = QMessageBox.question(
            self,
            "Videx",
            f"Move {counted(len(check.rejected), 'rejected file')} ({size}) to the "
            f"{TRASH_NAME}?\n\n"
            + "\n".join(names)
            + "\n\nThe catalog keeps their records. "
            + " ".join(notes),
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status.setText("Nothing moved.")
            return
        rejected, trash = check.rejected, self.trash
        self._move_to_trash(
            len(rejected), "rejected file", lambda emit: trash_all(rejected, trash, emit)
        )

    def _move_to_trash(
        self, total: int, noun: str, work: Callable[[tasks.Report], Trashed]
    ) -> None:
        """Run ``work``, which moves ``total`` confirmed files, and drop the moved rows."""
        self.status.setText(f"Moving {counted(total, noun)} to the {TRASH_NAME}…")

        def progress(value: object) -> None:
            if isinstance(value, int):
                self.progress.setValue(value * 1000 // total)
                self.status.setText(f"Moved {value} of {total} to the {TRASH_NAME}…")

        def finished(result: Trashed) -> None:
            self._busy(False)
            selected = self.selected_items()  # Before the list changes under the rows.
            self.batch.drop_paths(result.moved)
            self.refresh_table(selected)
            message = f"Moved {counted(len(result.moved), noun)} to the {TRASH_NAME}."
            if result.problems:
                message += f" Not moved: {first_few(result.problems)}"
            self.status.setText(message)
            self._work_ended()

        def failed(error: str) -> None:
            self._busy(False)
            self.redraw_rows()
            self.status.setText(f"Moving stopped: {error}")
            self._work_ended()

        # Moving needs no catalog client; once confirmed, every file is moved.
        self._busy(True)
        tasks.start(work, finished, failed, progress)

    # ------------------------------------------------------------ trashing duplicate copies

    def trash_duplicates(self) -> None:
        """Move collected copies of files listed more than once to the system trash, keeping
        one of each, after confirmation (docs/DESIGN.md "Removing duplicate copies")."""
        if self.running:
            return
        selected = self.selected_items()
        if not self.batch.saved_files(selected):
            QMessageBox.information(
                self, "Videx", "Collect files first; only saved files can be checked."
            )
            return
        check = self.batch.duplicates(selected)
        notes: list[str] = []
        if check.linked:
            notes.append(
                f"{counted(check.linked, 'hard link')} to a kept copy will stay, "
                "taking no extra space."
            )
        if not check.duplicates:
            where = "selected" if selected else "collected"
            self.status.setText(" ".join([f"No duplicates among the {where} files.", *notes]))
            return
        duplicates = check.duplicates
        lines = [duplicate_line(d) for d in duplicates[:CONFIRM_LIST_LIMIT]]
        if len(duplicates) > CONFIRM_LIST_LIMIT:
            lines.append(f"… and {len(duplicates) - CONFIRM_LIST_LIMIT} more")
        size = format_bytes(sum(d.item.hashed.fingerprint.byte_size for d in duplicates))
        answer = QMessageBox.question(
            self,
            "Videx",
            f"Move {counted(len(duplicates), 'duplicate file')} ({size}) to the {TRASH_NAME}? "
            "A duplicate has exactly the same bytes as the copy that stays.\n\n"
            + "\n".join(lines)
            + "\n\nThe catalog keeps every name and origin they were collected with. "
            + " ".join(notes),
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status.setText("Nothing moved.")
            return
        trash = self.trash
        self._move_to_trash(
            len(duplicates),
            "duplicate file",
            lambda emit: trash_duplicates(duplicates, trash, emit),
        )

    # ------------------------------------------------------------ catalog links

    def _open_item(self, item: CollectedFile) -> bool:
        file_id = item.catalog_file_id
        url = self.settings.server_url
        if file_id is None or not url:
            return False
        webbrowser.open(f"{url.rstrip('/')}/files/{file_id}")
        return True

    def _open_cell(self, row: int, _column: int) -> None:
        item = self._item_at(row)
        if item is not None and not self._open_item(item):
            self.status.setText(f"{item.path.name} is not in the catalog yet; collect it first.")

    def open_in_catalog(self) -> None:
        for item in self.selected_items():
            if self._open_item(item):
                return
        self.status.setText("Select a collected file to open it in the catalog.")

    # ------------------------------------------------------------ comparing and playing

    def compare_selected(self) -> None:
        selected = self.selected_items()
        if len(selected) != 2:
            self.copies.say("Select two files to compare.")
            return
        self.copies.compare_paths(selected[0].path, selected[1].path)

    def open_link(self, text: str) -> None:
        """Handle a catalog link (docs/DESIGN.md "Comparing local copies")."""
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        if not self.stopping:
            self.copies.open_link(text)
