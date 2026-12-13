"""Main collector window: select files, collect, review, rename, trash rejected files and
duplicate copies."""

import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast, override

import httpx
from pydantic import ValidationError
from PySide6.QtCore import (
    QByteArray,
    QFile,
    QPoint,
    QSettings,
    QStringListModel,
    Qt,
    QThreadPool,
    QTimer,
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

from videx_collector.batch import (
    Added,
    Batch,
    BatchProgress,
    Collected,
    FileStarted,
    Refreshed,
    collect_batch,
    refresh,
    retry,
)
from videx_collector.cache import HashCache
from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.collecting import (
    VIDEO_EXTENSIONS,
    CollectedFile,
    CollectState,
    needs_read_note,
)
from videx_collector.comparing import (
    DEFAULT_PROGRAM,
    CompareSettings,
    Viewer,
    compare_argv,
    launch,
)
from videx_collector.credentials import KeyStore
from videx_collector.links import CompareRequest, PlayRequest, parse_link
from videx_collector.locating import Candidate, Located, locate
from videx_collector.renaming import RenameItem
from videx_collector.trashing import (
    Duplicate,
    RejectedCheck,
    Trash,
    Trashed,
    find_rejected,
    trash_all,
    trash_duplicates,
)
from videx_collector.ui import tasks
from videx_collector.ui.dialogs import RenameDialog, ReviewDialog, SettingsDialog
from videx_collector.ui.server import checks_mismatch, server_summary
from videx_collector.ui.text import notes_line, notes_lines
from videx_collector.viewer_windows import Placement, ViewerWindows, window_system
from videx_contracts.api.previews import CollectionOrigin, Resolution
from videx_contracts.api.resources import ServerInfo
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
VIEWER_CHECK_MS = 3000  # A viewer that fails to open a file usually exits within this time.
VIEWER_PLACE_MS = 50  # How often to look for a new viewer's window, so it moves at once.
VIEWER_FOLLOW_MS = 500  # How often to note where a viewer's window is.
# Results that arrive together (a whole group of saves) are drawn together, at most this often.
ROW_REDRAW_MS = 100
# How often the main window asks the server whether it is reachable, and how long it waits.
SERVER_CHECK_MS = 60_000
SERVER_CHECK_TIMEOUT = httpx.Timeout(5.0)


type ConnectionState = Literal["connected", "mismatched", "rejected", "failing", "unreachable"]
# The mark and words beside the server's address, by what the last check found.
CONNECTION_LABELS: dict[ConnectionState, tuple[str, str]] = {
    "connected": ("#2e9d44", "Connected"),
    "mismatched": ("#d08a00", "Connected, checks differ"),
    "rejected": ("#d08a00", "Reachable, API key rejected"),
    "failing": ("#d08a00", "Reachable, but answering with errors"),
    "unreachable": ("#d0453a", "Not reachable"),
}


@dataclass(frozen=True)
class Connection:
    """What one check of the server found; ``detail`` goes in the tooltip."""

    state: ConnectionState
    detail: str
    info: ServerInfo | None = None  # What the server said, when it answered.


def check_connection(client: VidexClient) -> Connection:
    """Ask for ``/server-info``: it needs the API key, so success also proves the key works."""
    try:
        info = client.server_info()
    except ApiError as exc:
        if exc.status == 401:
            return Connection("rejected", "The server does not accept the API key in Settings.")
        return Connection("failing", f"The server answered {exc.status}: {exc.message}")
    except UncertainOutcome as exc:
        return Connection("unreachable", str(exc))
    except ValidationError:
        return Connection("failing", "The server's answer was not what this collector expects.")
    state: ConnectionState = "connected" if checks_mismatch(info) is None else "mismatched"
    return Connection(state, server_summary(info), info)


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


def system_trash(path: Path) -> bool:
    # PySide6 6.12 returns a bool, though its stubs declare (bool, path in trash).
    result: object = QFile.moveToTrash(str(path))
    if isinstance(result, tuple):
        return bool(cast(tuple[object, ...], result)[0])
    return bool(result)


# What an identity tag's status means, short for the cell and in full for its tooltip
# (docs/API.md section 4); "absent" and "consistent" need no note.
TAG_NOTES: dict[str, tuple[str, str]] = {
    "conflicting": (
        "Videx tag out of date",
        (
            "The [vx-…] tag in the filename does not match this file's catalog record. "
            "Renaming replaces it."
        ),
    ),
    "ambiguous": (
        "Videx tag unclear",
        (
            "The filename has several [vx-…] tags, or its tag matches several catalog files. "
            "Renaming waits until the filename is fixed."
        ),
    ),
    "malformed": (
        "Videx tag unreadable",
        (
            "The filename has a [vx-…] tag that cannot be read. "
            "Renaming waits until the filename is fixed."
        ),
    ),
    "unresolved": (
        "Videx tag unknown",
        "The [vx-…] tag in the filename matches no file in the catalog.",
    ),
}


def identification_cell(item: CollectedFile) -> tuple[str, str]:
    """The Identification column's text and tooltip; empty before the catalog was asked."""
    ident = item.identification
    if ident is None:
        return "", ""
    parts: list[str] = []
    tips: list[str] = []
    if (match := ident.exact_match) is not None:
        parts.append(
            f"v{match.video_id} · {match.assessment}"
            if match.video_id
            else f"unidentified · {match.assessment}"
        )
        tips.append(
            f"The catalog has this exact file as #{match.id}"
            + (f", assigned to video v{match.video_id}." if match.video_id else ", unassigned.")
        )
    elif item.result is not None and item.result.created:
        # Asked before the save: a new file is unassigned and unreviewed.
        parts.append("unidentified · unreviewed")
        tips.append(
            f"New in the catalog as #{item.result.file_id}, not assigned to a video yet. "
            "Use Open in catalog to see possible matches and assign it."
        )
    elif item.result is not None:
        parts.append("in the catalog")
        tips.append("Saved; use Refresh status to see its video and assessment.")
    else:
        parts.append("not in the catalog")
        tips.append("The catalog has no file with these exact bytes.")
    if (note := TAG_NOTES.get(ident.identity_hint.status)) is not None:
        parts.append(note[0])
        tips.append(note[1])
    return " · ".join(parts), "\n\n".join(tips)


def identification_sort_key(item: CollectedFile, text: str) -> tuple[int, int, str]:
    """Rows assigned to a video by video id as a number, so v9 comes before v10; then the
    other answers by their text; rows not asked yet last."""
    ident = item.identification
    if ident is not None and ident.exact_match is not None and ident.exact_match.video_id:
        return 0, ident.exact_match.video_id, text.casefold()
    return (1 if text else 2), 0, text.casefold()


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


def first_few(messages: list[str], limit: int = 3) -> str:
    """The first ``limit`` messages, and how many more there are."""
    text = "; ".join(messages[:limit])
    if len(messages) > limit:
        text += f" (and {len(messages) - limit} more)"
    return text


def list_size(count: int) -> str:
    return "the list is empty" if count == 0 else f"{count} file(s) in the list"


def adding_message(added: Added, listed: int) -> str:
    """What adding files did, including what was left out and why."""
    selection = added.selection
    parts = [f"Added {added.added} file(s); {list_size(listed)}."]
    if added.already_listed:
        parts.append(f"{added.already_listed} already listed.")
    if selection.left_out:
        parts.append(f"Left out {selection.left_out} file(s) that are not videos.")
    if selection.missing:
        parts.append(f"{selection.missing} selected item(s) no longer exist.")
    for folder, subfolders in selection.unsearched[:2]:
        parts.append(
            f"{folder.name} has no videos directly inside; tick Include subfolders to look in "
            f"its {subfolders} subfolder(s)."
        )
    return " ".join(parts)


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


def open_with_default_app(path: Path) -> bool:
    """Open ``path`` in the program the system uses for its file type; False when it cannot."""
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.absolute())))


class SortItem(QTableWidgetItem):
    """A cell that sorts by an explicit key instead of its display text."""

    def __init__(self, text: str, key: tuple[int, str] | tuple[int, int, str]) -> None:
        super().__init__(text)
        self.key = key

    @override
    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, SortItem):
            return self.key < other.key
        return super().__lt__(other)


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
        self.settings = settings or QSettings("Videx", "Collector")
        self.keys = keys or KeyStore()
        self.batch = Batch()
        self.running = False
        self.cancel_event = threading.Event()
        # Set to stop the search for a catalog link's files; None when none is running.
        self.lookup: threading.Event | None = None
        self.current_file = ""
        self.viewers: list[Viewer] = []
        self.viewer_windows = ViewerWindows(
            window_system(),
            Placement.parse(self._setting_str("compare/window")),
            lambda placement: self.settings.setValue("compare/window", placement.text()),
        )
        self.viewer_timer = QTimer(self)
        self.viewer_timer.timeout.connect(self._follow_viewers)
        # Items whose rows are out of date; ``_redraw_changed`` draws them in one pass.
        self.changed: list[CollectedFile] = []
        self.redraw_timer = QTimer(self)
        self.redraw_timer.setSingleShot(True)
        self.redraw_timer.setInterval(ROW_REDRAW_MS)
        self.redraw_timer.timeout.connect(self._redraw_changed)

        self.server_label = QLabel()
        self.connection_label = QLabel()
        self.connection_label.setTextFormat(Qt.TextFormat.RichText)
        # The settings the running check uses; None while none is running.
        self.checking: tuple[str, str] | None = None
        self.connection: Connection | None = None
        self.server_timer = QTimer(self)
        self.server_timer.setInterval(SERVER_CHECK_MS)
        self.server_timer.timeout.connect(self.check_server)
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
        self.read_outdated.setChecked(self._setting_bool("collect/read_outdated", True))
        self.read_outdated.toggled.connect(self._save_read_outdated)
        self.read_outdated.setVisible(cache is not None)
        # Re-reading every file covers the outdated ones too.
        self.reread.toggled.connect(self.read_outdated.setDisabled)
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
        # Comparing and playing report here, so collection progress does not overwrite them.
        self.viewer_status = QLabel()
        self.viewer_status.setWordWrap(True)
        self.viewer_status.setVisible(False)
        self.stop_lookup_button = QPushButton("Stop looking")
        self.stop_lookup_button.setVisible(False)
        self.stop_lookup_button.clicked.connect(self.stop_lookup)

        top = QHBoxLayout()
        top.addWidget(self.server_label)
        top.addWidget(self.connection_label, 1)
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
        viewer_row = QHBoxLayout()
        viewer_row.addWidget(self.viewer_status, 1)
        viewer_row.addWidget(self.stop_lookup_button)
        layout.addLayout(viewer_row)
        root = QWidget()
        root.setLayout(layout)
        self.setCentralWidget(root)
        geometry = self.settings.value("window/geometry")
        if not (isinstance(geometry, QByteArray) and self.restoreGeometry(geometry)):
            self.resize(1100, 620)
        self._update_server_label()
        self.check_server()
        self.server_timer.start()

    @property
    def items(self) -> list[CollectedFile]:
        return self.batch.items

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

    def _save_read_outdated(self, checked: bool) -> None:
        self.settings.setValue("collect/read_outdated", checked)

    def _save_origin_kind(self, _index: int) -> None:
        self.settings.setValue("origin/kind", self.origin_kind.currentData())

    @property
    def server_url(self) -> str:
        return self._setting_str("server_url")

    @property
    def ffprobe(self) -> str | None:
        return self._setting_str("ffprobe") or None

    @property
    def compare_settings(self) -> CompareSettings:
        try:
            values: object = json.loads(self._setting_str("compare/folders") or "[]")
        except ValueError:
            values = None
        folders = (
            [v for v in cast(list[object], values) if isinstance(v, str)]
            if isinstance(values, list)
            else []
        )
        return CompareSettings(
            self._setting_str("compare/program"), self._setting_str("compare/arguments"), folders
        )

    def save_compare_settings(self, compare: CompareSettings) -> None:
        self.settings.setValue("compare/program", compare.program)
        self.settings.setValue("compare/arguments", compare.arguments)
        self.settings.setValue("compare/folders", json.dumps(compare.folders))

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

    def _server_settings(self) -> tuple[str, str] | None:
        key = self.keys.load()
        return (self.server_url, key) if self.server_url and key else None

    def check_server(self) -> None:
        """Ask the server, in the background, whether it can be reached with these settings."""
        wanted = self._server_settings()
        if wanted is None:
            self.connection = None
            self.connection_label.setText("")
            self.connection_label.setToolTip("")
            return
        if self.connection is None:
            self.connection_label.setText("· Checking the server…")
            self.connection_label.setToolTip("")
        if self.checking is not None:
            return  # The running check asks again if the settings changed meanwhile.
        try:
            client = VidexClient(*wanted, timeout=SERVER_CHECK_TIMEOUT)
        except ValueError as exc:
            self._show_connection(Connection("unreachable", str(exc)))
            return
        self.checking = wanted

        def work(_: tasks.Report) -> Connection:
            with client:
                return check_connection(client)

        def finished(found: Connection) -> None:
            checked, self.checking = self.checking, None
            if checked != self._server_settings():  # Settings changed meanwhile: ask again.
                self.connection = None
                self.check_server()
                return
            self._show_connection(found)

        def failed(error: str) -> None:
            self.checking = None
            self._show_connection(Connection("failing", error))

        _ = tasks.start(work, finished, failed)

    def _show_connection(self, found: Connection) -> None:
        self.connection = found
        color, words = CONNECTION_LABELS[found.state]
        self.connection_label.setText(f'· <span style="color:{color}">●</span> {words}')
        self.connection_label.setToolTip(
            f"{found.detail}\nChecked at {time.strftime('%H:%M:%S')}; checked again every "
            f"{SERVER_CHECK_MS // 1000} s and after Settings are saved."
        )

    def open_settings(self) -> None:
        dialog = SettingsDialog(
            self, self.server_url, self.ffprobe or "", self.keys, self.compare_settings
        )
        if dialog.exec():
            self.settings.setValue("server_url", dialog.url.text().strip())
            self.settings.setValue("ffprobe", dialog.ffprobe.text().strip())
            self.save_compare_settings(dialog.compare_settings())
        self._update_server_label()
        self.connection = None  # Show "Checking" until the new settings have been tried.
        self.check_server()

    def client(self) -> VidexClient | None:
        key = self.keys.load()
        if not self.server_url or not key:
            QMessageBox.information(
                self, "Videx", "Set the server URL and API key in Settings first."
            )
            return None
        try:
            info = self.connection.info if self.connection is not None else None
            limit = info.max_batch_items if info is not None else None
            return VidexClient(self.server_url, key, batch_limit=limit)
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
        if not self.running and not self._may_forget(self.items, "Closing", "Close"):
            event.ignore()
            return
        self._drop_lookup()
        self.server_timer.stop()
        self.viewer_timer.stop()
        self.viewer_windows.stop()
        for viewer in self.viewers:
            viewer.close()  # The viewers stay open; only their captured output is dropped.
        self.viewers = []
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
        """Add files to the list, also while work runs: they wait for the next Collect."""
        if not paths:
            return
        added = self.batch.add(paths, self.subfolders.isChecked())
        self.refresh_table()
        message = adding_message(added, len(self.items))
        if self.running:
            message += " They are collected by the next Collect."
        self.status.setText(message)

    def _may_forget(self, items: list[CollectedFile], doing: str, verb: str) -> bool:
        """Whether dropping ``items`` from the list is fine: asks first when any has a save
        the server has not confirmed, since only the list remembers to retry it."""
        unconfirmed = sum(1 for item in items if item.state == "uncertain")
        if not unconfirmed:
            return True
        answer = QMessageBox.question(
            self,
            "Videx",
            f"{unconfirmed} file(s) have saves the server has not confirmed. {doing} "
            f"forgets them, and they may need collecting again. {verb} anyway?",
        )
        return answer == QMessageBox.StandardButton.Yes

    def clear(self) -> None:
        if self.running or not self._may_forget(self.items, "Clearing the list", "Clear"):
            return
        self.batch.clear()
        self.status.setText("The list is empty.")
        self.refresh_table()

    def remove_selected(self) -> None:
        if self.running:
            return
        selected = self.selected_items()
        if not selected or not self._may_forget(selected, "Removing them", "Remove"):
            return
        self.batch.remove(selected)
        self.status.setText(f"Removed {len(selected)}; {list_size(len(self.items))}.")
        self.refresh_table()

    # ------------------------------------------------------------ table

    def refresh_table(self) -> None:
        self.changed.clear()  # Every row is drawn again.
        self.redraw_timer.stop()
        self.table.setSortingEnabled(False)  # Rows would move while they are filled.
        self.table.setRowCount(len(self.items))
        for row, item in enumerate(self.items):
            self._fill_row(row, row, item)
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
        file_id = catalog_file_id(item)
        catalog = "" if file_id is None else f"#{file_id}"
        catalog_key = sys.maxsize if file_id is None else file_id
        if item.result is not None:
            catalog_tip = f"Saved as catalog file {catalog}. Double-click to open it."
        elif file_id is not None:
            catalog_tip = (
                f"The same bytes are catalog file {catalog}, but this encounter is not "
                "saved yet. Double-click to open it."
            )
        else:
            catalog_tip = ""
        hint, hint_tip = identification_cell(item)
        notes = [item.message, *item.warnings]
        details = notes_line(notes)
        cells = [
            SortItem(item.path.name, (0, item.path.name.casefold())),
            SortItem(STATE_LABELS[item.state], (STATE_ORDER[item.state], "")),
            SortItem(catalog, (catalog_key, "")),
            SortItem(hint, identification_sort_key(item, hint)),
            SortItem(details, (0 if details else 1, details.casefold())),
        ]
        cells[0].setData(ITEM_INDEX_ROLE, index)
        cells[0].setToolTip(str(item.path))
        cells[1].setToolTip(cells[1].text())
        cells[2].setToolTip(catalog_tip)
        if item.result is None and file_id is not None:
            font = cells[2].font()
            font.setItalic(True)  # Known, but this encounter is not saved.
            cells[2].setFont(font)
        cells[3].setToolTip(hint_tip)
        cells[4].setToolTip(notes_lines(notes))
        if color := STATE_COLORS.get(item.state):
            cells[1].setBackground(QColor(color))
            cells[1].setForeground(QColor(STATE_TEXT_COLOR))
        for col, cell in enumerate(cells):
            self.table.setItem(row, col, cell)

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
        compare = menu.addAction("Compare side by side")
        compare.setEnabled(len(selected) == 2)
        compare.setToolTip("Open the two selected files in the comparison viewer.")
        compare.triggered.connect(self.compare_selected)
        play = menu.addAction("Play")
        play.setEnabled(len(selected) == 1)
        play.setToolTip("Open the selected file in the default video player.")
        play.triggered.connect(lambda: self.play_path(first.path))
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
            "the hash cache spared."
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

    def _busy(self, busy: bool, cancellable: bool = False) -> None:
        self.running = busy
        for widget in (
            self.clear_button,
            self.collect_button,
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
            self.status.setText("Cancelling after the current read…")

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
    ) -> None:
        """Run ``work`` off the UI thread with ``client``, closing the client afterwards.

        The window is busy until it ends: then ``done`` gets the result, or the status line
        reads ``"{stopped}: {error}"``. Check ``self.cancel_event`` in ``done`` if cancellable.
        """
        self._busy(True, cancellable=cancellable)

        def run(report: tasks.Report) -> T:
            with client:
                return work(client, report)

        def finished(value: T) -> None:
            self._busy(False)
            done(value)

        def failed(error: str) -> None:
            self._busy(False)
            self.status.setText(f"{stopped}: {error}")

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
        self.refresh_table()
        self.collect(only=fresh)

    def collect(self, only: list[CollectedFile] | None = None) -> None:
        """Collect every row still to collect, or only the rows in ``only``."""
        targets, job = self.batch.collect_job(
            self.ffprobe,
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
        cancelled = self.cancel_event.is_set
        needing_read: list[CollectedFile] = []  # Sent with incomplete detected issues.

        def work(client: VidexClient, emit: tasks.Report) -> None:
            collect_batch(client, job, emit, cancelled)

        def progress(value: object) -> None:
            if isinstance(value, FileStarted):
                self.current_file = f"Collecting {value.index + 1} of {value.total}: {value.name}"
                self.status.setText(self.current_file)
            elif isinstance(value, BatchProgress):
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

        self._run(client, work, done, "Collection stopped", progress=progress, cancellable=True)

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

    def retry_selected(self) -> None:
        selected = self.selected_items()
        if len(selected) != 1:
            QMessageBox.information(self, "Videx", "Select one file to retry or review.")
            return
        item = selected[0]
        if not item.retryable:
            QMessageBox.information(
                self, "Videx", "Only unconfirmed or review items can be retried."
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
            self.refresh_table()

        self._run(client, lambda c, _: retry(c, working, resolutions), finished, "Retry stopped")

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
            self.refresh_table()
            message = f"Refreshed {len(value.results)} of {len(targets)} file(s)."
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
        with client:
            try:
                names = client.restorable_filenames(item.file_id)
            except Exception as exc:  # noqa: BLE001 — any failure becomes a dialog, not a crash.
                QMessageBox.warning(self, "Videx", f"Could not load rename history: {exc}")
                return
            names = [n for n in names if n != item.path.name]
            if not names:
                QMessageBox.information(
                    self, "Videx", "This file has no other names in its rename history."
                )
                return
            name, ok = QInputDialog.getItem(
                self, "Restore name", "Previous filename:", names, 0, False
            )
            if not ok:
                return
            item.restore_filename = name
            self._run_renames(client, [item])

    def _run_renames(self, client: VidexClient, items: list[RenameItem]) -> None:
        """Run the rename dialog, then follow the files it moved."""
        dialog = RenameDialog(self, client, items)
        dialog.exec()  # It refuses to close while work runs, so the client is free afterwards.
        self.batch.sync_renamed(dialog.items)
        self.refresh_table()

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
        self.status.setText(f"Checking {total} file(s) in the catalog…")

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
        rejected, trash = check.rejected, self.trash
        self._move_to_trash(
            len(rejected), "rejected file(s)", lambda emit: trash_all(rejected, trash, emit)
        )

    def _move_to_trash(
        self, total: int, what: str, work: Callable[[tasks.Report], Trashed]
    ) -> None:
        """Run ``work``, which moves ``total`` confirmed files, and drop the moved rows."""
        self.status.setText(f"Moving {total} file(s) to the {TRASH_NAME}…")

        def progress(value: object) -> None:
            if isinstance(value, int):
                self.progress.setValue(value * 1000 // total)
                self.status.setText(f"Moved {value} of {total} to the {TRASH_NAME}…")

        def finished(result: Trashed) -> None:
            self._busy(False)
            self.batch.drop_paths(result.moved)
            self.refresh_table()
            message = f"Moved {len(result.moved)} {what} to the {TRASH_NAME}."
            if result.problems:
                message += f" Not moved: {first_few(result.problems)}"
            self.status.setText(message)

        def failed(error: str) -> None:
            self._busy(False)
            self.refresh_table()
            self.status.setText(f"Moving stopped: {error}")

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
                f"{check.linked} hard link(s) to a kept copy take no extra space and stay."
            )
        if not check.duplicates:
            where = "selected" if selected else "collected"
            self.status.setText(" ".join([f"No duplicates among the {where} files.", *notes]))
            return
        duplicates = check.duplicates
        lines = [duplicate_line(d) for d in duplicates[:CONFIRM_LIST_LIMIT]]
        if len(duplicates) > CONFIRM_LIST_LIMIT:
            lines.append(f"… and {len(duplicates) - CONFIRM_LIST_LIMIT} more")
        answer = QMessageBox.question(
            self,
            "Videx",
            f"Move {len(duplicates)} duplicate file(s) to the {TRASH_NAME}? Each has exactly "
            "the same bytes as the file it is kept with.\n\n"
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
            "duplicate file(s)",
            lambda emit: trash_duplicates(duplicates, trash, emit),
        )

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

    # ------------------------------------------------------------ comparing

    def _say(self, text: str) -> None:
        """Report on comparing or playing, on a line of its own beside the work status."""
        self.viewer_status.setText(text)
        self.viewer_status.setVisible(bool(text))

    def compare_selected(self) -> None:
        selected = self.selected_items()
        if len(selected) != 2:
            self._say("Select two files to compare.")
            return
        self.compare_paths(selected[0].path, selected[1].path)

    def compare_paths(self, left: Path, right: Path, notes: list[str] | None = None) -> bool:
        """Open ``left`` and ``right`` in the configured viewer; False when it did not start."""
        for path in (left, right):
            if not path.is_file():
                self._say(f"Not compared: {path} is no longer there.")
                return False
        compare = self.compare_settings
        program = compare.program or DEFAULT_PROGRAM
        try:
            argv = compare_argv(compare.program, compare.arguments, left, right)
            viewer = launch(argv)
        except ValueError as exc:
            QMessageBox.warning(self, "Videx", f"Check the comparing settings: {exc}.")
            return False
        except OSError as exc:
            QMessageBox.warning(
                self,
                "Videx",
                f"Could not start {program}: {exc.strerror or exc}\n\n"
                "Set the viewer program in Settings.",
            )
            return False
        for old in [v for v in self.viewers if v.finished()]:
            old.close()
            self.viewers.remove(old)
        self.viewers.append(viewer)
        self.viewer_windows.watch(viewer.process.pid, viewer.finished, time.monotonic())
        self._follow_viewers()
        name = Path(program).name
        message = f"Comparing {left.name} (left) with {right.name} (right) in {name}."
        self._say(" ".join([message, *(notes or [])]))
        QTimer.singleShot(VIEWER_CHECK_MS, self, lambda: self._check_viewer(viewer, name))
        return True

    def _check_viewer(self, viewer: Viewer, name: str) -> None:
        if (failure := viewer.failure()) is not None:
            self._say(f"{name} stopped: {failure}")

    def _follow_viewers(self) -> None:
        """Move a new viewer's window to where the last one was, and note where it goes."""
        if not self.viewer_windows.tick(time.monotonic()):
            self.viewer_timer.stop()
            return
        placing = self.viewer_windows.placing()
        self.viewer_timer.start(VIEWER_PLACE_MS if placing else VIEWER_FOLLOW_MS)

    # ------------------------------------------------------------ playing

    def play_path(self, path: Path, notes: list[str] | None = None) -> bool:
        """Open ``path`` in the default video player (docs/DESIGN.md "Playing a local copy");
        False when it was not opened."""
        if not path.is_file():
            self._say(f"Not played: {path} is no longer there.")
            return False
        # A link from any web page can lead here, so only video files are handed to the
        # system: whatever opens other file types could run them.
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            QMessageBox.warning(
                self, "Videx", f"Not played: {path.name} does not have a video file extension."
            )
            self._say("Not played.")
            return False
        if not open_with_default_app(path):
            QMessageBox.warning(
                self, "Videx", f"Could not open {path.name}: no program is set to play it."
            )
            self._say("Not played.")
            return False
        message = f"Playing {path.name} in the default player."
        self._say(" ".join([message, *(notes or [])]))
        return True

    # ------------------------------------------------------------ links from the catalog

    def open_link(self, text: str) -> None:
        """Handle a catalog link (docs/DESIGN.md "Comparing local copies")."""
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        match parse_link(text):
            case CompareRequest(left, right):
                self.compare_catalog_files(left, right)
            case PlayRequest(file_id):
                self.play_catalog_file(file_id)
            case None:
                self._say("Ignored a link that is not a comparison or play request.")

    def listed_copies(self) -> dict[int, Path]:
        """Catalog files in the current list whose local copy is unchanged since hashing."""
        listed: dict[int, Path] = {}
        for item in self.items:
            file_id = catalog_file_id(item)
            if file_id is None or file_id in listed or item.hashed is None:
                continue
            if item.hashed.snapshot.matches(item.path):
                listed[file_id] = item.path
        return listed

    def compare_catalog_files(self, left: int, right: int) -> None:
        """Find local copies of two catalog files, then compare them."""
        self._find_catalog_files("compare", [left, right])

    def play_catalog_file(self, file_id: int) -> None:
        """Find a local copy of a catalog file, then play it."""
        self._find_catalog_files("play", [file_id])

    def _find_catalog_files(self, purpose: Purpose, file_ids: list[int]) -> None:
        """Look for local copies on a worker thread, then compare or play them. This runs
        beside collection and other work, and a newer link replaces a search still running."""
        self._drop_lookup()
        listed = self.listed_copies()
        if all(file_id in listed for file_id in file_ids):
            self._use_paths(purpose, [listed[file_id] for file_id in file_ids], [])
            return
        client = self.client()
        if client is None:
            return
        folders = [Path(f) for f in self.compare_settings.folders]
        cache = self.cache
        lookup = threading.Event()
        self.lookup = lookup
        self.stop_lookup_button.setEnabled(True)
        self.stop_lookup_button.setVisible(True)
        self._say(f"Looking for {' and '.join(f'#{i}' for i in file_ids)}…")

        def run(_: tasks.Report) -> tuple[list[Located], list[str]]:
            with client:
                return locate(client, file_ids, listed, folders, cache, lookup.is_set)

        def finished(value: tuple[list[Located], list[str]]) -> None:
            if self.lookup is not lookup:  # Replaced by a newer link, or the window closed.
                return
            self._end_lookup()
            if lookup.is_set():
                self._say(f"{WORDING[purpose].noun} cancelled.")
                return
            results, problems = value
            self.use_located(purpose, results, problems, bool(folders))

        def failed(error: str) -> None:
            if self.lookup is not lookup:
                return
            self._end_lookup()
            self._say(f"Could not look for the files: {error}")

        _ = tasks.start(run, finished, failed)

    def stop_lookup(self) -> None:
        """Stop looking for a catalog link's files; the search ends before the next folder."""
        if self.lookup is not None and not self.lookup.is_set():
            self.lookup.set()
            self.stop_lookup_button.setEnabled(False)
            self._say("Stopping the search…")

    def _drop_lookup(self) -> None:
        """Stop a search still running and ignore its result."""
        if self.lookup is not None:
            self.lookup.set()
            self._end_lookup()

    def _end_lookup(self) -> None:
        self.lookup = None
        self.stop_lookup_button.setVisible(False)

    def compare_located(self, results: list[Located], problems: list[str], searched: bool) -> None:
        self.use_located("compare", results, problems, searched)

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
                    self, "Videx", f"Could not read the catalog file {result.error}"
                )
                self._say(f"Not {wording.past}.")
                return
            chosen = self._choose_copy(result, role, searched, wording.verb)
            if chosen is None:
                self._say(f"Not {wording.past}.")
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
                self,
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
            self,
            "Videx",
            f"{label}{role} was not found {where}. Select the file yourself?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return None
        name, _ = QFileDialog.getOpenFileName(
            self, f"Select {label}", self.last_folder, VIDEO_FILE_FILTER
        )
        if not name:
            return None
        path = Path(name)
        expected = result.record.fingerprint.byte_size if result.record is not None else None
        try:
            size = path.stat().st_size
        except OSError as exc:
            QMessageBox.warning(self, "Videx", f"Could not read {path.name}: {exc.strerror}")
            return None
        if expected is not None and size != expected:
            answer = QMessageBox.question(
                self,
                "Videx",
                f"{path.name} is {format_bytes(size)} ({size} bytes), but the catalog file "
                f"{label} is {format_bytes(expected)} ({expected} bytes), so it is a different "
                f"file. {verb} it anyway?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return None
            return path, f"#{result.file_id} is a file you selected with a different size."
        return path, f"#{result.file_id} is a file you selected, not confirmed by hash."


def duplicate_line(duplicate: Duplicate) -> str:
    """A confirmation line: the copy to trash and the one kept, by full path when their names
    alone would not tell them apart."""
    item, kept = duplicate.item.path, duplicate.kept.path
    if item.name == kept.name:
        return f"{item}  (kept: {kept})"
    return f"{item.name}  (kept: {kept.name})"


def _match_note(file_id: int, candidate: Candidate) -> str:
    if candidate.confirmed:
        return ""
    return f"#{file_id} was matched by {MATCH_NOTES[candidate.kind]}, not by hash."
