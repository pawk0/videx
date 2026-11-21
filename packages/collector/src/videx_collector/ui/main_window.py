"""Main collector window: select files, collect, review, rename."""

import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import override

from pydantic import ValidationError
from PySide6.QtCore import QSettings
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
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

from videx_collector.client import VidexClient
from videx_collector.collecting import (
    CollectedFile,
    collect_one,
    expand_selection,
    resolve_review,
    save,
)
from videx_collector.credentials import KeyStore
from videx_collector.renaming import RenameItem
from videx_collector.ui import tasks
from videx_collector.ui.dialogs import RenameDialog, ReviewDialog, SettingsDialog
from videx_contracts.api.previews import CollectionOrigin
from videx_contracts.api.resources import Suggestion
from videx_contracts.common import OriginInput

STATE_LABELS = {
    "queued": "Queued",
    "saved": "Saved",
    "review": "Needs review",
    "merge_required": "Merge in catalog",
    "uncertain": "Unconfirmed — retry",
    "failed": "Failed",
}
COLUMNS = ["File", "Status", "Catalog", "Identification", "Details"]
ORIGIN_KIND_LABELS = {"website": "Website name", "url": "Web URL", "magnet": "Magnet link"}


def suggestions_tooltip(suggestions: list[Suggestion]) -> str:
    lines = [
        f"{'Video v' if s.kind == 'video' else 'Provisional file #'}{s.id}: "
        + ", ".join(r.replace("_", " ") for r in s.reasons)
        for s in suggestions
    ]
    lines.append("Use Open in catalog to review and assign.")
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class FileStarted:
    index: int
    total: int
    name: str


@dataclass(frozen=True, slots=True)
class BytesRead:
    done: int
    total: int


class MainWindow(QMainWindow):
    def __init__(self, keys: KeyStore | None = None, settings: QSettings | None = None) -> None:
        super().__init__()
        self.setWindowTitle("Videx Collector")
        self.setAcceptDrops(True)
        self.settings = settings or QSettings("Videx", "Collector")
        self.keys = keys or KeyStore()
        self.items: list[CollectedFile] = []
        self.selected_paths: list[Path] = []
        self.running = False

        self.server_label = QLabel()
        settings_button = QPushButton("Settings…")
        settings_button.clicked.connect(self.open_settings)
        add_files = QPushButton("Add files…")
        add_files.clicked.connect(self.add_files)
        add_folder = QPushButton("Add folder…")
        add_folder.clicked.connect(self.add_folder)
        self.subfolders = QCheckBox("Include subfolders")
        self.subfolders.setChecked(False)
        clear = QPushButton("Clear")
        clear.clicked.connect(self.clear)
        self.origin_kind = QComboBox()
        for kind, label in ORIGIN_KIND_LABELS.items():
            self.origin_kind.addItem(label, kind)
        self.origin_value = QLineEdit()
        self.origin_value.setPlaceholderText("Origin (optional): website name, URL, or magnet link")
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
        self.retry_button = QPushButton("Retry / review")
        self.retry_button.clicked.connect(self.retry_selected)
        self.rename_button = QPushButton("Rename…")
        self.rename_button.clicked.connect(self.rename_selected)
        self.restore_button = QPushButton("Restore name…")
        self.restore_button.clicked.connect(self.restore_selected)
        self.open_button = QPushButton("Open in catalog")
        self.open_button.clicked.connect(self.open_in_catalog)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.status = QLabel("Drop files or folders here, or use Add files / Add folder.")
        self.status.setWordWrap(True)

        top = QHBoxLayout()
        top.addWidget(self.server_label, 1)
        top.addWidget(settings_button)
        selection = QHBoxLayout()
        for widget in (add_files, add_folder, self.subfolders, clear):
            selection.addWidget(widget)
        selection.addStretch(1)
        selection.addWidget(self.collect_button)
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
        self.resize(1100, 620)
        self._update_server_label()

    # ------------------------------------------------------------ configuration

    @property
    def server_url(self) -> str:
        value = self.settings.value("server_url", "")
        return value if isinstance(value, str) else ""

    @property
    def ffprobe(self) -> str | None:
        value = self.settings.value("ffprobe", "")
        return value if isinstance(value, str) and value else None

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
        names, _ = QFileDialog.getOpenFileNames(self, "Select video files")
        self.add_paths([Path(n) for n in names])

    def add_folder(self) -> None:
        name = QFileDialog.getExistingDirectory(self, "Select a folder")
        if name:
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

    # ------------------------------------------------------------ table

    def refresh_table(self) -> None:
        self.table.setRowCount(len(self.items))
        for row, item in enumerate(self.items):
            catalog = ""
            if item.result is not None:
                catalog = f"#{item.result.file_id}"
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
            for col, value in enumerate(
                [item.path.name, STATE_LABELS[item.state], catalog, hint, details]
            ):
                cell = QTableWidgetItem(value)
                tip = str(item.path) if col == 0 else ((hint_tip or value) if col == 3 else value)
                cell.setToolTip(tip)
                self.table.setItem(row, col, cell)
        self.table.resizeColumnsToContents()

    def selected_items(self) -> list[CollectedFile]:
        rows = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        return [self.items[r] for r in rows if r < len(self.items)]

    # ------------------------------------------------------------ collection

    def _busy(self, busy: bool) -> None:
        self.running = busy
        for widget in (
            self.collect_button,
            self.retry_button,
            self.rename_button,
            self.restore_button,
            self.origin_kind,
            self.origin_value,
            self.origin_label,
            self.origin_filenames,
        ):
            widget.setEnabled(not busy)
        self.progress.setVisible(busy)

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
        self._busy(True)
        ffprobe = self.ffprobe
        paths = [i.path for i in targets]

        def work(emit: Callable[[object], None]) -> object:
            results: list[CollectedFile] = []
            for index, path in enumerate(paths):
                emit(FileStarted(index, len(paths), path.name))

                def read(done: int, total: int) -> None:
                    emit(BytesRead(done, total))

                item = collect_one(client, path, ffprobe, progress=read, origins=origins)
                results.append(item)
                emit(item)
            client.close()
            return results

        def progress(value: object) -> None:
            if isinstance(value, FileStarted):
                self.status.setText(f"Collecting {value.index + 1} of {value.total}: {value.name}")
            elif isinstance(value, BytesRead):
                self.progress.setMaximum(max(1, value.total // 1024))
                self.progress.setValue(value.done // 1024)
            elif isinstance(value, CollectedFile):
                self._replace(value)

        def done(_: object) -> None:
            self._busy(False)
            counts: dict[str, int] = {}
            for item in self.items:
                counts[item.state] = counts.get(item.state, 0) + 1
            self.status.setText(", ".join(f"{STATE_LABELS[k]}: {v}" for k, v in counts.items()))

        def failed(error: str) -> None:
            self._busy(False)
            self.status.setText(f"Collection stopped: {error}")

        tasks.start(work, done, failed, progress)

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
        except Exception as exc:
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

    def open_in_catalog(self) -> None:
        selected = [i for i in self.selected_items() if i.result is not None]
        if not selected or not self.server_url:
            return
        result = selected[0].result
        assert result is not None
        webbrowser.open(f"{self.server_url.rstrip('/')}/files/{result.file_id}")
