"""Main collector window: select files, collect, review, rename, trash rejected files."""

import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast, override

from pydantic import ValidationError
from PySide6.QtCore import (
    QByteArray,
    QFile,
    QPoint,
    QSettings,
    QStringListModel,
    Qt,
    QThreadPool,
    QUrl,
)
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QDesktopServices,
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
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.collecting import (
    VIDEO_EXTENSIONS,
    CollectedFile,
    CollectState,
    collect_one,
    expand_selection,
    resolve_review,
    save,
)
from videx_collector.credentials import KeyStore
from videx_collector.renaming import RenameItem
from videx_collector.trashing import RejectedCheck, Trash, TrashItem, find_rejected, move_to_trash
from videx_collector.ui import tasks
from videx_collector.ui.dialogs import RenameDialog, ReviewDialog, SettingsDialog
from videx_contracts.api.previews import CollectionOrigin
from videx_contracts.api.resources import IdentificationResult, Suggestion
from videx_contracts.common import OriginInput

STATE_LABELS: dict[CollectState, str] = {
    "queued": "Queued",
    "saved": "Saved",
    "review": "Needs review",
    "merge_required": "Merge in catalog",
    "uncertain": "Unconfirmed — retry",
    "failed": "Failed",
}
# Sort order for the Status column: what needs attention first.
STATE_ORDER: dict[CollectState, int] = {
    "failed": 0,
    "uncertain": 1,
    "review": 2,
    "merge_required": 3,
    "queued": 4,
    "saved": 5,
}
# Light backgrounds with a fixed dark text color, so cells stay readable in dark themes too.
STATE_COLORS: dict[CollectState, str] = {
    "saved": "#d6efd8",
    "review": "#fdf0c2",
    "merge_required": "#fdf0c2",
    "uncertain": "#ffdcb8",
    "failed": "#f7cfcf",
}
STATE_TEXT_COLOR = "#1b1b1b"
COLUMNS = ["File", "Status", "Catalog", "Identification", "Details"]
ORIGIN_KIND_LABELS = {"website": "Website name", "url": "Web URL", "magnet": "Magnet link"}
VIDEO_FILE_FILTER = (
    "Video files (" + " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTENSIONS)) + ");;All files (*)"
)
RECENT_ORIGINS_LIMIT = 20
ITEM_INDEX_ROLE = Qt.ItemDataRole.UserRole
STOP_WAIT_MS = 35_000  # Longer than the HTTP timeout, so an in-flight save can finish.
TRASH_NAME = "Recycle Bin" if sys.platform == "win32" else "Trash"
CONFIRM_LIST_LIMIT = 15


def system_trash(path: Path) -> bool:
    # PySide6 6.12 returns a bool, though its stubs declare (bool, path in trash).
    result: object = QFile.moveToTrash(str(path))
    if isinstance(result, tuple):
        return bool(cast(tuple[object, ...], result)[0])
    return bool(result)


def suggestions_tooltip(suggestions: list[Suggestion]) -> str:
    lines = [
        f"{'Video v' if s.kind == 'video' else 'Provisional file #'}{s.id}: "
        + ", ".join(r.replace("_", " ") for r in s.reasons)
        for s in suggestions
    ]
    lines.append("Use Open in catalog to review and assign.")
    return "\n".join(lines)


def format_bytes(value: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.2f} TB"


def format_duration(seconds: float) -> str:
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def catalog_file_id(item: CollectedFile) -> int | None:
    """The catalog file this row refers to: the saved record, or an exact match found earlier."""
    if item.result is not None:
        return item.result.file_id
    if item.identification is not None and item.identification.exact_match is not None:
        return item.identification.exact_match.id
    return None


def explorer_path(path: Path) -> str:
    # absolute(), not resolve(): Explorer should select the path the user sees, not a link target.
    return os.path.normpath(path.absolute())


def reveal_in_file_manager(path: Path) -> None:
    if sys.platform == "win32":
        # Explorer parses its own command line: only the path may be quoted. A list argument
        # would quote "/select,<path>" as a whole when it has spaces, and Explorer would then
        # ignore it and open Documents instead.
        subprocess.Popen(f'explorer /select,"{explorer_path(path)}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])  # noqa: S607 — macOS system tool on PATH
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))


class SortItem(QTableWidgetItem):
    """A cell that sorts by an explicit key instead of its display text."""

    def __init__(self, text: str, key: tuple[int, str]) -> None:
        super().__init__(text)
        self.key = key

    @override
    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, SortItem):
            return self.key < other.key
        return super().__lt__(other)


@dataclass(frozen=True, slots=True)
class FileStarted:
    index: int
    total: int
    name: str


@dataclass(frozen=True, slots=True)
class BatchProgress:
    done: int
    total: int
    elapsed: float


@dataclass(frozen=True, slots=True)
class Refreshed:
    results: list[tuple[CollectedFile, IdentificationResult]]
    errors: list[str]


class MainWindow(QMainWindow):
    def __init__(
        self,
        keys: KeyStore | None = None,
        settings: QSettings | None = None,
        trash: Trash = system_trash,
    ) -> None:
        super().__init__()
        self.trash = trash
        self.setWindowTitle("Videx Collector")
        self.setAcceptDrops(True)
        self.settings = settings or QSettings("Videx", "Collector")
        self.keys = keys or KeyStore()
        self.items: list[CollectedFile] = []
        self.running = False
        self.cancel_event = threading.Event()
        self.current_file = ""

        self.server_label = QLabel()
        settings_button = QPushButton("Settings…")
        settings_button.clicked.connect(self.open_settings)
        self.add_files_button = QPushButton("Add files…")
        self.add_files_button.clicked.connect(self.add_files)
        self.add_folder_button = QPushButton("Add folder…")
        self.add_folder_button.clicked.connect(self.add_folder)
        self.subfolders = QCheckBox("Include subfolders")
        self.subfolders.setChecked(self._setting_bool("include_subfolders", False))
        self.subfolders.toggled.connect(self._save_subfolders)
        self.clear_button = QPushButton("Clear")
        self.clear_button.clicked.connect(self.clear)
        self.origin_kind = QComboBox()
        for kind, label in ORIGIN_KIND_LABELS.items():
            self.origin_kind.addItem(label, kind)
        saved_kind = self.origin_kind.findData(self._setting_str("origin/kind"))
        if saved_kind >= 0:
            self.origin_kind.setCurrentIndex(saved_kind)
        self.origin_kind.currentIndexChanged.connect(self._save_origin_kind)
        self.origin_value = QLineEdit()
        self.origin_value.setPlaceholderText("Origin (optional): website name, URL, or magnet link")
        self.recent_origins = QStringListModel(self._recent_origins(), self)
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
        origin_tip = "Attached to every file saved by the next Collect. Leave empty for none."
        for widget in (self.origin_kind, self.origin_value, self.origin_label):
            widget.setToolTip(origin_tip)
        self.collect_button = QPushButton("Collect")
        self.collect_button.clicked.connect(self.collect)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setToolTip("Stop after the current read; unsaved files stay queued.")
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
        self.auto_size_columns = True
        header_state = self.settings.value("window/table_header")
        if isinstance(header_state, QByteArray) and header.restoreState(header_state):
            self.auto_size_columns = False
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setVisible(False)
        self.status = QLabel("Drop files or folders here, or use Add files / Add folder.")
        self.status.setWordWrap(True)

        top = QHBoxLayout()
        top.addWidget(self.server_label, 1)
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
        root = QWidget()
        root.setLayout(layout)
        self.setCentralWidget(root)
        geometry = self.settings.value("window/geometry")
        if not (isinstance(geometry, QByteArray) and self.restoreGeometry(geometry)):
            self.resize(1100, 620)
        self._update_server_label()

    # ------------------------------------------------------------ configuration

    def _setting_str(self, key: str) -> str:
        value = self.settings.value(key, "")
        return value if isinstance(value, str) else ""

    def _setting_bool(self, key: str, default: bool) -> bool:
        value = self.settings.value(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):  # INI files store booleans as text.
            return value.lower() == "true"
        return default

    def _save_subfolders(self, checked: bool) -> None:
        self.settings.setValue("include_subfolders", checked)

    def _save_origin_kind(self, _index: int) -> None:
        self.settings.setValue("origin/kind", self.origin_kind.currentData())

    @property
    def server_url(self) -> str:
        return self._setting_str("server_url")

    @property
    def ffprobe(self) -> str | None:
        return self._setting_str("ffprobe") or None

    @property
    def last_folder(self) -> str:
        return self._setting_str("last_folder")

    def _recent_origins(self) -> list[str]:
        try:
            values: object = json.loads(self._setting_str("origin/recent") or "[]")
        except ValueError:
            return []
        if not isinstance(values, list):
            return []
        return [v for v in cast(list[object], values) if isinstance(v, str)][:RECENT_ORIGINS_LIMIT]

    def remember_origin(self, value: str) -> None:
        recent = [value, *(v for v in self.recent_origins.stringList() if v != value)]
        recent = recent[:RECENT_ORIGINS_LIMIT]
        self.recent_origins.setStringList(recent)
        self.settings.setValue("origin/recent", json.dumps(recent))

    def _update_server_label(self) -> None:
        key = (
            "key saved"
            if self.keys.persistent and self.keys.load()
            else ("key for this session only" if self.keys.load() else "no API key")
        )
        self.server_label.setText(f"Server: {self.server_url or 'not configured'} · {key}")

    def open_settings(self) -> None:
        dialog = SettingsDialog(self, self.server_url, self.ffprobe or "", self.keys)
        if dialog.exec():
            self.settings.setValue("server_url", dialog.url.text().strip())
            self.settings.setValue("ffprobe", dialog.ffprobe.text().strip())
        self._update_server_label()

    def client(self) -> VidexClient | None:
        key = self.keys.load()
        if not self.server_url or not key:
            QMessageBox.information(
                self, "Videx", "Set the server URL and API key in Settings first."
            )
            return None
        try:
            return VidexClient(self.server_url, key)
        except ValueError as exc:
            QMessageBox.warning(self, "Videx", str(exc))
            return None

    # ------------------------------------------------------------ closing

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.running:
            answer = QMessageBox.question(
                self,
                "Videx",
                "Work is still running. Stop it and close? Files not saved yet stay unsaved.",
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.cancel_event.set()
            self.status.setText("Stopping…")
            QThreadPool.globalInstance().waitForDone(STOP_WAIT_MS)
        unconfirmed = sum(1 for i in self.items if i.state == "uncertain")
        if unconfirmed and not self.running:
            answer = QMessageBox.question(
                self,
                "Videx",
                f"{unconfirmed} file(s) have saves the server has not confirmed. Closing "
                "forgets them, and they may need collecting again. Close anyway?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self.settings.setValue("window/geometry", self.saveGeometry())
        self.settings.setValue("window/table_header", self.table.horizontalHeader().saveState())
        super().closeEvent(event)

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
            self, "Select video files", self.last_folder, VIDEO_FILE_FILTER
        )
        if names:
            self.settings.setValue("last_folder", str(Path(names[0]).parent))
        self.add_paths([Path(n) for n in names])

    def add_folder(self) -> None:
        name = QFileDialog.getExistingDirectory(self, "Select a folder", self.last_folder)
        if name:
            self.settings.setValue("last_folder", name)
            self.add_paths([Path(name)])

    def add_paths(self, paths: list[Path]) -> None:
        if self.running:
            return
        found = expand_selection(paths, self.subfolders.isChecked())
        known = {i.path for i in self.items}
        for path in found:
            if path not in known:
                self.items.append(CollectedFile(path))
        self.status.setText(f"{len(self.items)} file(s) selected.")
        self.refresh_table()

    def clear(self) -> None:
        if not self.running:
            self.items = []
            self.refresh_table()

    def remove_selected(self) -> None:
        if self.running:
            return
        selected = {id(i) for i in self.selected_items()}
        if not selected:
            return
        self.items = [i for i in self.items if id(i) not in selected]
        self.status.setText(f"{len(self.items)} file(s) selected.")
        self.refresh_table()

    # ------------------------------------------------------------ table

    def refresh_table(self) -> None:
        self.table.setSortingEnabled(False)  # Rows would move while they are filled.
        self.table.setRowCount(len(self.items))
        for row, item in enumerate(self.items):
            catalog = ""
            catalog_key = sys.maxsize
            if item.result is not None:
                catalog = f"#{item.result.file_id}"
                catalog_key = item.result.file_id
            hint = ""
            hint_tip = ""
            if item.identification is not None:
                ident = item.identification
                if ident.exact_match is not None:
                    match = ident.exact_match
                    hint = (
                        f"v{match.video_id} · {match.assessment}"
                        if match.video_id
                        else f"unidentified · {match.assessment}"
                    )
                elif ident.suggestions:
                    hint = f"{len(ident.suggestions)} possible match(es)"
                    hint_tip = suggestions_tooltip(ident.suggestions)
                if ident.identity_hint.status not in ("absent", "consistent"):
                    hint += f" · tag {ident.identity_hint.status}"
            details = "; ".join([m for m in [item.message, *item.warnings] if m])
            cells = [
                SortItem(item.path.name, (0, item.path.name.casefold())),
                SortItem(STATE_LABELS[item.state], (STATE_ORDER[item.state], "")),
                SortItem(catalog, (catalog_key, "")),
                SortItem(hint, (0 if hint else 1, hint.casefold())),
                SortItem(details, (0 if details else 1, details.casefold())),
            ]
            cells[0].setData(ITEM_INDEX_ROLE, row)
            cells[0].setToolTip(str(item.path))
            cells[1].setToolTip(cells[1].text())
            cells[2].setToolTip(catalog)
            cells[3].setToolTip(hint_tip or hint)
            cells[4].setToolTip(details)
            if color := STATE_COLORS.get(item.state):
                cells[1].setBackground(QColor(color))
                cells[1].setForeground(QColor(STATE_TEXT_COLOR))
            for col, cell in enumerate(cells):
                self.table.setItem(row, col, cell)
        self.table.setSortingEnabled(True)  # Re-applies the current sort, if any.
        if self.auto_size_columns:
            self.table.resizeColumnsToContents()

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
        open_action.setEnabled(bool(self.server_url) and catalog_file_id(first) is not None)
        open_action.triggered.connect(lambda: self._open_item(first))
        reveal = menu.addAction("Show in folder")
        reveal.triggered.connect(lambda: reveal_in_file_manager(first.path))
        menu.addSeparator()
        copy_path = menu.addAction("Copy path")
        copy_path.triggered.connect(lambda: self._copy([str(i.path) for i in selected]))
        hashes = [i.hashed.fingerprint.full_hash for i in selected if i.hashed is not None]
        copy_hash = menu.addAction("Copy hash")
        copy_hash.setEnabled(bool(hashes))
        copy_hash.triggered.connect(lambda: self._copy(hashes))
        menu.addSeparator()
        retry = menu.addAction("Retry / review")
        retry.setEnabled(
            not self.running and len(selected) == 1 and first.state in ("review", "uncertain")
        )
        retry.triggered.connect(self.retry_selected)
        rename = menu.addAction("Rename…")
        rename.setEnabled(not self.running and any(i.state == "saved" for i in selected))
        rename.triggered.connect(self.rename_selected)
        trash = menu.addAction(f"Move to {TRASH_NAME} if rejected…")
        trash.setEnabled(not self.running and any(i.state == "saved" for i in selected))
        trash.triggered.connect(self.trash_rejected)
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

    def _busy(self, busy: bool, cancellable: bool = False) -> None:
        self.running = busy
        for widget in (
            self.add_files_button,
            self.add_folder_button,
            self.clear_button,
            self.collect_button,
            self.retry_button,
            self.rename_button,
            self.restore_button,
            self.trash_button,
            self.refresh_button,
            self.origin_kind,
            self.origin_value,
            self.origin_label,
            self.origin_filenames,
        ):
            widget.setEnabled(not busy)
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
            self.status.setText("Cancelling after the current read…")

    def _summary(self) -> str:
        counts: dict[CollectState, int] = {}
        for item in self.items:
            counts[item.state] = counts.get(item.state, 0) + 1
        return ", ".join(f"{STATE_LABELS[k]}: {v}" for k, v in counts.items())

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

    def collect(self) -> None:
        targets = [i for i in self.items if i.state in ("queued", "failed")]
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
        self._busy(True, cancellable=True)
        ffprobe = self.ffprobe
        paths = [i.path for i in targets]
        sizes: list[int] = []
        for path in paths:
            try:
                sizes.append(path.stat().st_size)
            except OSError:
                sizes.append(0)
        total = sum(sizes)
        cancelled = self.cancel_event.is_set

        def work(emit: Callable[[object], None]) -> object:
            started = time.monotonic()
            finished_bytes = 0
            try:
                for index, path in enumerate(paths):
                    if cancelled():
                        break
                    emit(FileStarted(index, len(paths), path.name))

                    def read(done: int, _total: int, base: int = finished_bytes) -> None:
                        emit(BatchProgress(base + done, total, time.monotonic() - started))

                    item = collect_one(
                        client, path, ffprobe, progress=read, cancelled=cancelled, origins=origins
                    )
                    emit(item)
                    finished_bytes += sizes[index]
            finally:
                client.close()
            return None

        def progress(value: object) -> None:
            if isinstance(value, FileStarted):
                self.current_file = f"Collecting {value.index + 1} of {value.total}: {value.name}"
                self.status.setText(self.current_file)
            elif isinstance(value, BatchProgress):
                self._show_progress(value)
            elif isinstance(value, CollectedFile):
                self._replace(value)

        def done(_: object) -> None:
            was_cancelled = self.cancel_event.is_set()
            self._busy(False)
            prefix = "Cancelled. " if was_cancelled else ""
            self.status.setText(prefix + self._summary())

        def failed(error: str) -> None:
            self._busy(False)
            self.status.setText(f"Collection stopped: {error}")

        tasks.start(work, done, failed, progress)

    def _show_progress(self, value: BatchProgress) -> None:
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

    def _replace(self, finished: CollectedFile) -> None:
        for index, item in enumerate(self.items):
            if item.path == finished.path:
                self.items[index] = finished
        self.refresh_table()

    def retry_selected(self) -> None:
        selected = self.selected_items()
        if len(selected) != 1:
            QMessageBox.information(self, "Videx", "Select one file to retry or review.")
            return
        item = selected[0]
        client = self.client()
        if client is None:
            return
        if item.state == "review":
            dialog = ReviewDialog(self, item.path.name, item.conflicts)
            if not dialog.exec():
                return
            resolutions = dialog.resolutions()

            def work(_: Callable[[object], None]) -> object:
                resolve_review(client, item, resolutions)
                return item
        elif item.state == "uncertain":

            def work(_: Callable[[object], None]) -> object:
                save(client, item)  # Same command and operation ID.
                return item
        else:
            QMessageBox.information(
                self, "Videx", "Only unconfirmed or review items can be retried."
            )
            return
        self._busy(True)

        def finished(_: object) -> None:
            self._busy(False)
            self.refresh_table()

        def failed(error: str) -> None:
            self._busy(False)
            self.status.setText(error)

        tasks.start(work, finished, failed)

    # ------------------------------------------------------------ catalog status

    def refresh_status(self) -> None:
        """Identify already-hashed files again, so catalog changes made in the browser show."""
        targets = [i for i in self.items if i.hashed is not None and i.inspection is not None]
        if not targets:
            self.status.setText("Collect files first; only hashed files can be refreshed.")
            return
        client = self.client()
        if client is None:
            return
        self._busy(True, cancellable=True)
        cancelled = self.cancel_event.is_set

        def work(emit: Callable[[object], None]) -> object:
            results: list[tuple[CollectedFile, IdentificationResult]] = []
            errors: list[str] = []
            try:
                for index, item in enumerate(targets):
                    if cancelled():
                        break
                    emit(index)
                    assert item.hashed is not None and item.inspection is not None
                    try:
                        result = client.identify(
                            item.hashed.fingerprint, item.path.name, item.inspection.technical
                        )
                    except (ApiError, UncertainOutcome) as exc:
                        errors.append(f"{item.path.name}: {exc}")
                        continue
                    results.append((item, result))
            finally:
                client.close()
            return Refreshed(results, errors)

        def progress(value: object) -> None:
            if isinstance(value, int):
                self.progress.setValue((value + 1) * 1000 // len(targets))
                self.status.setText(f"Refreshing {value + 1} of {len(targets)}…")

        def done(value: object) -> None:
            self._busy(False)
            assert isinstance(value, Refreshed)
            for item, result in value.results:
                item.identification = result
            self.refresh_table()
            message = f"Refreshed {len(value.results)} of {len(targets)} file(s)."
            if value.errors:
                message += f" Failed: {'; '.join(value.errors[:3])}"
                if len(value.errors) > 3:
                    message += f" (and {len(value.errors) - 3} more)"
            self.status.setText(message)

        def failed(error: str) -> None:
            self._busy(False)
            self.status.setText(f"Refresh stopped: {error}")

        tasks.start(work, done, failed, progress)

    # ------------------------------------------------------------ renaming

    def _rename_items(self, mode: str) -> list[RenameItem]:
        out: list[RenameItem] = []
        for item in self.selected_items() or self.items:
            if item.state == "saved" and item.result is not None and item.hashed is not None:
                out.append(
                    RenameItem(
                        item.path,
                        item.result.file_id,
                        item.hashed,
                        "normal" if mode == "normal" else "restore",
                    )
                )
        return out

    def rename_selected(self) -> None:
        items = self._rename_items("normal")
        if not items:
            QMessageBox.information(
                self, "Videx", "Collect files first; only saved files can be renamed."
            )
            return
        client = self.client()
        if client is None:
            return
        RenameDialog(self, client, items).exec()
        self._sync_paths(items)

    def restore_selected(self) -> None:
        selected = [i for i in self.selected_items() if i.state == "saved"]
        if len(selected) != 1:
            QMessageBox.information(
                self, "Videx", "Select one saved file to restore a previous name."
            )
            return
        client = self.client()
        if client is None:
            return
        source = selected[0]
        assert source.result is not None and source.hashed is not None
        try:
            names = client.restorable_filenames(source.result.file_id)
        except Exception as exc:  # noqa: BLE001 — any failure becomes a dialog, not a crash.
            QMessageBox.warning(self, "Videx", f"Could not load rename history: {exc}")
            return
        names = [n for n in names if n != source.path.name]
        if not names:
            QMessageBox.information(
                self, "Videx", "This file has no other names in its rename history."
            )
            return
        name, ok = QInputDialog.getItem(self, "Restore name", "Previous filename:", names, 0, False)
        if not ok:
            return
        item = RenameItem(source.path, source.result.file_id, source.hashed, "restore", name)
        RenameDialog(self, client, [item]).exec()
        self._sync_paths([item])

    def _sync_paths(self, renamed: list[RenameItem]) -> None:
        for rename in renamed:
            if rename.renamed_to is None:
                continue
            for item in self.items:
                if (
                    item.result is not None
                    and item.result.file_id == rename.file_id
                    and item.hashed is rename.hashed
                ):
                    item.path = rename.renamed_to
                    item.message = f"Renamed to {rename.renamed_to.name}"
        self.refresh_table()

    # ------------------------------------------------------------ trashing rejected files

    def trash_rejected(self) -> None:
        """Move files the catalog marks as rejected to the system trash, after confirmation."""
        candidates = [
            TrashItem(item.path, item.result.file_id, item.hashed)
            for item in self.selected_items() or self.items
            if item.state == "saved" and item.result is not None and item.hashed is not None
        ]
        if not candidates:
            QMessageBox.information(
                self, "Videx", "Collect files first; only saved files can be checked."
            )
            return
        client = self.client()
        if client is None:
            return
        self._busy(True, cancellable=True)
        cancelled = self.cancel_event.is_set
        self.status.setText(f"Checking {len(candidates)} file(s) in the catalog…")

        def work(_: Callable[[object], None]) -> object:
            try:
                return find_rejected(client, candidates, cancelled)
            finally:
                client.close()

        def done(value: object) -> None:
            self._busy(False)
            assert isinstance(value, RejectedCheck)
            self.confirm_trash(value)

        def failed(error: str) -> None:
            self._busy(False)
            self.status.setText(f"Check stopped: {error}")

        tasks.start(work, done, failed)

    def confirm_trash(self, check: RejectedCheck) -> None:
        notes: list[str] = []
        if check.not_rejected:
            notes.append(f"{check.not_rejected} file(s) not rejected are left alone.")
        if check.errors:
            notes.append(f"Could not check: {'; '.join(check.errors[:3])}")
        if not check.rejected:
            self.status.setText(" ".join(["No rejected files to move.", *notes]))
            return
        names = [item.path.name for item in check.rejected[:CONFIRM_LIST_LIMIT]]
        if len(check.rejected) > CONFIRM_LIST_LIMIT:
            names.append(f"… and {len(check.rejected) - CONFIRM_LIST_LIMIT} more")
        answer = QMessageBox.question(
            self,
            "Videx",
            f"Move {len(check.rejected)} rejected file(s) to the {TRASH_NAME}?\n\n"
            + "\n".join(names)
            + "\n\nThe catalog keeps their records. "
            + " ".join(notes),
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status.setText("Nothing moved.")
            return
        moved: set[Path] = set()
        problems: list[str] = []
        for item in check.rejected:
            problem = move_to_trash(item, self.trash)
            if problem is None:
                moved.add(item.path)
            else:
                problems.append(f"{item.path.name}: {problem}")
        self.items = [i for i in self.items if i.path not in moved]
        self.refresh_table()
        message = f"Moved {len(moved)} rejected file(s) to the {TRASH_NAME}."
        if problems:
            message += f" Not moved: {'; '.join(problems[:3])}"
            if len(problems) > 3:
                message += f" (and {len(problems) - 3} more)"
        self.status.setText(message)

    # ------------------------------------------------------------ catalog links

    def _open_item(self, item: CollectedFile) -> bool:
        file_id = catalog_file_id(item)
        if file_id is None or not self.server_url:
            return False
        webbrowser.open(f"{self.server_url.rstrip('/')}/files/{file_id}")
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
