"""Settings, collection review, and rename/restore dialogs."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import override

from pydantic import JsonValue
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from videx_collector import links
from videx_collector.client import VidexClient, normalize_base_url
from videx_collector.comparing import DEFAULT_ARGUMENTS, CompareSettings, compare_argv
from videx_collector.credentials import KeyStore
from videx_collector.renaming import (
    RenameItem,
    RenameState,
    preview_items,
    report_pending,
    run_batch,
)
from videx_collector.ui import tasks
from videx_collector.ui.server import server_summary
from videx_collector.ui.text import counted, notes_line
from videx_collector.version import collector_version
from videx_contracts.api.previews import Conflict, Resolution
from videx_contracts.api.resources import ServerInfo


class SettingsDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        url: str,
        ffprobe: str,
        keys: KeyStore,
        compare: CompareSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Collector settings")
        self.keys = keys
        compare = compare or CompareSettings()
        self.url = QLineEdit(url)
        self.url.setPlaceholderText("https://videx.example.lan or http://192.168.1.10:8000")
        # Show the saved key masked so the field does not look empty; it is only
        # written back when the user changes it.
        self.saved_key = keys.load() or ""
        self.key = QLineEdit(self.saved_key)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("Paste the server's API key")
        self.ffprobe = QLineEdit(ffprobe)
        self.ffprobe.setPlaceholderText("ffprobe on PATH")
        storage = (
            "The key is saved in the system credential store."
            if keys.persistent
            else "No credential store is available: the key is kept for this session only "
            "and must be entered again after the collector closes."
        )
        self.storage = QLabel(storage)
        self.storage.setWordWrap(True)
        self.test_result = QLabel("")
        self.test_result.setWordWrap(True)
        test = QPushButton("Test connection")
        test.clicked.connect(self._test)

        form = QFormLayout()
        form.addRow("Server URL", self.url)
        form.addRow("API key", self.key)
        form.addRow("ffprobe path", self.ffprobe)
        comparing = self._compare_group(compare)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.storage)
        row = QHBoxLayout()
        row.addWidget(test)
        row.addWidget(self.test_result, 1)
        layout.addLayout(row)
        layout.addWidget(comparing)
        bottom = QHBoxLayout()
        self.version = QLabel(f"Videx Collector {collector_version()}")
        self.version.setEnabled(False)  # Drawn in the theme's muted text color.
        bottom.addWidget(self.version)
        bottom.addStretch(1)
        bottom.addWidget(buttons)
        layout.addLayout(bottom)

    def _compare_group(self, compare: CompareSettings) -> QGroupBox:
        """Viewer, library folders, and catalog links (docs/DESIGN.md "Comparing local copies")."""
        self.compare_program = QLineEdit(compare.program)
        self.compare_program.setPlaceholderText("video-compare on PATH")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_program)
        program = QHBoxLayout()
        program.addWidget(self.compare_program, 1)
        program.addWidget(browse)
        self.compare_arguments = QLineEdit(compare.arguments)
        self.compare_arguments.setPlaceholderText(DEFAULT_ARGUMENTS)
        self.compare_arguments.setToolTip(
            "{left} and {right} become the two files' paths. Use double quotes around an "
            "argument with spaces. For example: -m hstack {left} {right}"
        )
        self.line_up = QCheckBox("Skip an intro that only one of the files has")
        self.line_up.setChecked(compare.line_up)
        self.line_up.setToolTip(
            "Compares the sound, or the pictures, at the start of both files before opening "
            "them, so that both show the same scene. Needs video-compare and ffmpeg."
        )
        self.folders = QListWidget()
        self.folders.addItems(compare.folders)
        self.folders.setMaximumHeight(110)
        self.folders.setToolTip(
            "Where catalog links look for files, including subfolders. Only names and sizes "
            "are read; nothing is remembered."
        )
        add_folder = QPushButton("Add…")
        add_folder.clicked.connect(self._add_folder)
        remove_folder = QPushButton("Remove")
        remove_folder.clicked.connect(self._remove_folder)
        folder_buttons = QVBoxLayout()
        folder_buttons.addWidget(add_folder)
        folder_buttons.addWidget(remove_folder)
        folder_buttons.addStretch(1)
        folders = QHBoxLayout()
        folders.addWidget(self.folders, 1)
        folders.addLayout(folder_buttons)
        form = QFormLayout()
        form.addRow("Viewer program", program)
        form.addRow("Arguments", self.compare_arguments)
        form.addRow("", self.line_up)
        form.addRow("Library folders", folders)
        self.links_status = QLabel()
        self.links_status.setWordWrap(True)
        self.links_button = QPushButton()
        self.links_button.clicked.connect(self._toggle_links)
        if links.can_register():
            row = QHBoxLayout()
            row.addWidget(self.links_status, 1)
            row.addWidget(self.links_button)
            form.addRow("Catalog links", row)
            self._show_links()
        group = QGroupBox("Comparing")
        group.setLayout(form)
        return group

    def compare_settings(self) -> CompareSettings:
        return CompareSettings(
            self.compare_program.text().strip(),
            self.compare_arguments.text().strip(),
            [item.text() for i in range(self.folders.count()) if (item := self.folders.item(i))],
            self.line_up.isChecked(),
        )

    def _browse_program(self) -> None:
        name, _ = QFileDialog.getOpenFileName(
            self, "Comparison viewer", self.compare_program.text()
        )
        if name:
            self.compare_program.setText(str(Path(name)))

    def _add_folder(self) -> None:
        name = QFileDialog.getExistingDirectory(self, "Library folder")
        if not name:
            return
        folder = str(Path(name))
        current = self.compare_settings().folders
        if folder not in current:
            self.folders.addItem(folder)

    def _remove_folder(self) -> None:
        for item in self.folders.selectedItems():
            _ = self.folders.takeItem(self.folders.row(item))

    def _show_links(self) -> None:
        registered = links.registered_command()
        if registered == links.handler_command():
            self.links_status.setText(
                "“Watch” and “Play” links in the catalog open in this collector."
            )
            self.links_button.setText("Stop opening links")
        else:
            self.links_status.setText(
                "Not set up. “Watch” and “Play” links in the catalog need this collector "
                "to open them."
                if registered is None
                else "Set up for another copy of the collector."
            )
            self.links_button.setText("Open links here")

    def _toggle_links(self) -> None:
        try:
            if links.registered_command() == links.handler_command():
                links.unregister()
            else:
                links.register(links.handler_command())
        except OSError as exc:
            QMessageBox.warning(self, "Settings", f"Could not change the link setting: {exc}")
        self._show_links()

    def _key(self) -> str | None:
        return self.key.text().strip() or self.keys.load()

    def _test(self) -> None:
        try:
            url = normalize_base_url(self.url.text())
        except ValueError as exc:
            self.test_result.setText(str(exc))
            return
        key = self._key()
        if not key:
            self.test_result.setText("Enter the API key.")
            return
        self.test_result.setText("Connecting…")

        def work(_: tasks.Report) -> ServerInfo:
            with VidexClient(url, key) as client:
                return client.server_info()

        tasks.start(
            work,
            lambda info: self.test_result.setText(f"Connected. {server_summary(info)}"),
            lambda error: self.test_result.setText(f"Failed: {error}"),
        )

    def _accept(self) -> None:
        try:
            normalize_base_url(self.url.text())
        except ValueError as exc:
            QMessageBox.warning(self, "Settings", str(exc))
            return
        compare = self.compare_settings()
        try:
            _ = compare_argv(compare.program, compare.arguments, Path("a"), Path("b"))
        except ValueError as exc:
            QMessageBox.warning(self, "Settings", f"Comparing: {exc}.")
            return
        new_key = self.key.text().strip()
        if new_key and new_key != self.saved_key:
            if len(new_key) < 32:
                QMessageBox.warning(self, "Settings", "API keys are at least 32 characters.")
                return
            saved = self.keys.save(new_key)
            if not saved:
                QMessageBox.information(
                    self, "Settings", "The key is not being saved; it lasts for this session only."
                )
        self.accept()


# Readable names for the review keys the server sends (docs/API.md section 7), by last part.
FIELD_LABELS = {
    "duration_us": "Duration",
    "container": "Container",
    "bitrate_bps": "Bitrate",
    "primary_video": "Video stream",
    "label": "Origin label",
    "notes": "Origin notes",
}
VIDEO_PARTS = {
    "video_codec": "codec",
    "width": "size",
    "height": "size",
    "scan_type": "scan type",
}
CHOICE_LABELS = {"current": "Keep catalog value", "incoming": "Use collected value"}


def field_label(key: str) -> str:
    """``/technical/duration_us`` becomes ``Duration``; unknown keys are shown as sent."""
    return FIELD_LABELS.get(key.rsplit("/", 1)[-1], key)


def _duration(us: int) -> str:
    seconds, micro = divmod(us, 1_000_000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    clock = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"
    return f"{clock}.{micro // 1000:03d}"


def _video(value: dict[str, JsonValue]) -> str:
    width, height = value.get("width"), value.get("height")
    parts = [
        str(value.get("video_codec") or "unknown codec"),
        f"{width}x{height}" if width is not None and height is not None else "unknown size",
        str(value.get("scan_type") or "unknown scan type"),
    ]
    return " · ".join(parts)


def format_value(key: str, value: JsonValue, exact: bool = False) -> str:
    """A conflict value as a person reads it; ``exact`` adds the raw number where rounding
    could hide the difference."""
    name = key.rsplit("/", 1)[-1]
    if value is None:
        return "(none)" if name in ("label", "notes") else "unknown"
    if name == "duration_us" and isinstance(value, int):
        text = _duration(value)
        return f"{text} ({value:,} µs)" if exact else text
    if name == "bitrate_bps" and isinstance(value, int):
        text = f"{value / 1_000_000:.2f} Mb/s"
        return f"{text} ({value:,} b/s)" if exact else text
    if name == "primary_video" and isinstance(value, dict):
        return _video(value)
    if isinstance(value, str):
        return value
    return json.dumps(value)


def differing_parts(current: JsonValue, incoming: JsonValue) -> list[str]:
    """The video stream parts that differ, for a ``primary_video`` conflict."""
    if not isinstance(current, dict) or not isinstance(incoming, dict):
        return []
    parts: list[str] = []
    for name, part in VIDEO_PARTS.items():
        if current.get(name) != incoming.get(name) and part not in parts:
            parts.append(part)
    return parts


class ReviewDialog(QDialog):
    """Choose current or incoming values for each collection conflict. Every row needs an
    explicit choice (docs/DESIGN.md "Identification workflow"): none is preselected."""

    def __init__(self, parent: QWidget | None, filename: str, conflicts: list[Conflict]) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Review: {filename}")
        self.conflicts = conflicts
        self.choices: list[QComboBox] = []
        layout = QVBoxLayout(self)
        intro = QLabel(
            "These values read from the file differ from the catalog. Choose which to keep "
            "for each one; nothing is saved until you confirm."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        table = QTableWidget(len(conflicts), 4)
        table.setHorizontalHeaderLabels(["Field", "Catalog", "Collected", "Keep"])
        table.verticalHeader().setVisible(False)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        for column in (1, 2):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        for row, conflict in enumerate(conflicts):
            label = field_label(conflict.key)
            parts = differing_parts(conflict.current, conflict.incoming)
            if parts:
                label += f" ({', '.join(parts)} differ)"
            exact = format_value(conflict.key, conflict.current) == format_value(
                conflict.key, conflict.incoming
            )
            values = [
                label,
                format_value(conflict.key, conflict.current, exact),
                format_value(conflict.key, conflict.incoming, exact),
            ]
            for column, text in enumerate(values):
                cell = QTableWidgetItem(text)
                cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                cell.setToolTip(conflict.key if column == 0 else text)
                table.setItem(row, column, cell)
            combo = QComboBox()
            combo.addItem("Choose…", None)
            for choice in ("current", "incoming"):
                if choice in conflict.choices:
                    combo.addItem(CHOICE_LABELS[choice], choice)
            combo.currentIndexChanged.connect(self._update)
            table.setCellWidget(row, 3, combo)
            self.choices.append(combo)
        layout.addWidget(table)
        keep_all = QPushButton("Keep all catalog values")
        # Bound methods, not lambdas: a lambda holding ``self`` keeps the dialog alive until Qt
        # shuts down, and deleting it after the application crashes on exit.
        keep_all.clicked.connect(self.keep_all_catalog)
        use_all = QPushButton("Use all collected values")
        use_all.clicked.connect(self.use_all_collected)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        row_layout = QHBoxLayout()
        row_layout.addWidget(keep_all)
        row_layout.addWidget(use_all)
        row_layout.addStretch(1)
        row_layout.addWidget(self.buttons)
        layout.addLayout(row_layout)
        self.resize(820, 320)
        self._update()

    def keep_all_catalog(self) -> None:
        self._choose_all("current")

    def use_all_collected(self) -> None:
        self._choose_all("incoming")

    def _choose_all(self, choice: str) -> None:
        for combo in self.choices:
            index = combo.findData(choice)
            if index >= 0:
                combo.setCurrentIndex(index)

    def _update(self) -> None:
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(all(combo.currentData() is not None for combo in self.choices))

    def resolutions(self) -> list[Resolution]:
        out: list[Resolution] = []
        for conflict, combo in zip(self.conflicts, self.choices, strict=True):
            choice = "incoming" if combo.currentData() == "incoming" else "current"
            out.append(Resolution(key=conflict.key, choice=choice))
        return out


STATE_LABELS: dict[RenameState, str] = {
    "new": "Waiting",
    "ready": "Ready",
    "unchanged": "Already correct",
    "blocked": "Blocked",
    "skipped": "Skipped",
    "paused": "Paused",
    "failed": "Failed",
    "pending_report": "Renamed; catalog update pending",
    "reported": "Done",
    "report_rejected": "Renamed; report refused",
}


@dataclass(frozen=True, slots=True)
class RowUpdate:
    """A rename row changed by background work: ``item`` replaces row ``row``."""

    row: int
    item: RenameItem


class RenameDialog(QDialog):
    """Preview, confirm, and run renames; keeps pending reports while open."""

    def __init__(
        self, parent: QWidget | None, client: VidexClient, items: list[RenameItem]
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Rename preview")
        self.client = client
        self.items = items
        self.busy = False
        self.table = QTableWidget(len(items), 4)
        self.table.setHorizontalHeaderLabels(["Current name", "New name", "Status", "Notes"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.status = QLabel("Fetching previews…")
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.confirm = QPushButton("Confirm renames")
        self.confirm.setEnabled(False)
        self.confirm.clicked.connect(self._run)
        self.retry = QPushButton("Retry catalog update")
        self.retry.setVisible(False)
        self.retry.clicked.connect(self._retry_report)
        self.refresh = QPushButton("Refresh previews")
        self.refresh.clicked.connect(self._preview)
        close = QPushButton("Close")
        close.clicked.connect(self._close)
        layout = QVBoxLayout(self)
        layout.addWidget(self.table)
        layout.addWidget(self.progress)
        layout.addWidget(self.status)
        row = QHBoxLayout()
        row.addWidget(self.refresh)
        row.addStretch(1)
        row.addWidget(self.retry)
        row.addWidget(self.confirm)
        row.addWidget(close)
        layout.addLayout(row)
        self.resize(1000, 420)
        self._render()
        self._preview()

    def _render(self) -> None:
        """Redraw every row and fit the columns; see ``_render_row`` for one row."""
        for row in range(len(self.items)):
            self._render_row(row)
        self.table.resizeColumnsToContents()
        self._render_controls()

    def _render_row(self, row: int) -> None:
        item = self.items[row]
        notes = notes_line([item.message, *item.warnings])
        values = [item.path.name, item.new_filename or "", STATE_LABELS[item.state], notes]
        for col, value in enumerate(values):
            cell = QTableWidgetItem(value)
            cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, col, cell)

    def _render_controls(self) -> None:
        ready = sum(1 for i in self.items if i.state == "ready")
        pending = any(i.state == "pending_report" for i in self.items)
        self.confirm.setEnabled(ready > 0 and not self.busy and not pending)
        self.retry.setVisible(pending)
        self.refresh.setEnabled(not self.busy and not pending)

    def _set_busy(self, busy: bool, message: str) -> None:
        self.busy = busy
        self.status.setText(message)
        self.progress.setVisible(busy)
        self._render()

    def _start(
        self,
        message: str,
        indexes: list[int],
        step: Callable[[list[RenameItem], Callable[[RenameItem], None]], None],
        then: Callable[[], None],
        total: int | None = None,
    ) -> None:
        """Run ``step`` on copies of the given rows; each copy reported back replaces its row.

        The worker never touches ``self.items``: rows are copied here and put back on the UI
        thread, both as each item changes (``update``) and when the step ends.

        ``message`` is shown with ``{done}`` and ``{total}`` filled in as rows report back;
        ``total`` is how many rows ``step`` handles, all of ``indexes`` unless given.
        """
        copies = [self.items[i].copy() for i in indexes]
        rows = {id(c): i for c, i in zip(copies, indexes, strict=True)}
        count = len(indexes) if total is None else total
        handled: set[int] = set()
        self.progress.setRange(0, max(count, 1))
        self.progress.setValue(0)
        self._set_busy(True, message.format(done=0, total=count))

        def work(report: tasks.Report) -> list[RowUpdate]:
            def update(item: RenameItem) -> None:
                report(RowUpdate(rows[id(item)], item.copy()))

            try:
                step(copies, update)
            except BaseException:
                # Keep what already happened (a local rename and its pending report) visible.
                for copy in copies:
                    update(copy)
                raise
            return [RowUpdate(rows[id(c)], c) for c in copies]

        def progress(value: object) -> None:
            # Only the changed row: redrawing and measuring every row on each update made a
            # long batch quadratic. Columns are fitted once the step ends.
            if isinstance(value, RowUpdate):
                self._put(value)
                self._render_row(value.row)
                self._render_controls()
                if self.busy and value.row not in handled:
                    handled.add(value.row)
                    done = min(len(handled), count)
                    self.progress.setValue(done)
                    self.status.setText(message.format(done=done, total=count))

        def finished(updates: list[RowUpdate]) -> None:
            for update in updates:
                self._put(update)
            then()

        tasks.start(work, finished, self._failed, progress)

    def _put(self, update: RowUpdate) -> None:
        self.items[update.row] = update.item

    def _preview(self) -> None:
        def step(items: list[RenameItem], update: Callable[[RenameItem], None]) -> None:
            preview_items(self.client, items, update)

        indexes = [i for i, item in enumerate(self.items) if item.previewable]
        self._start("Fetching previews: {done} of {total}…", indexes, step, self._previewed)

    def _previewed(self) -> None:
        ready = sum(1 for i in self.items if i.state == "ready")
        self._set_busy(
            False, f"{counted(ready, 'file')} ready. Review the new names, then confirm."
        )

    def _run(self) -> None:
        def step(items: list[RenameItem], update: Callable[[RenameItem], None]) -> None:
            run_batch(self.client, items, on_update=update)

        indexes = list(range(len(self.items)))
        ready = sum(1 for item in self.items if item.state == "ready")
        self._start("Renaming {done} of {total}…", indexes, step, self._finished, ready)

    def _retry_report(self) -> None:
        def step(items: list[RenameItem], update: Callable[[RenameItem], None]) -> None:
            for item in items:
                report_pending(self.client, item)
                update(item)

        indexes = [i for i, item in enumerate(self.items) if item.state == "pending_report"]
        self._start(
            "Retrying the catalog update: {done} of {total}…", indexes, step, self._finished
        )

    def _finished(self) -> None:
        pending = any(i.state == "pending_report" for i in self.items)
        paused = any(i.state == "paused" for i in self.items)
        if pending:
            message = (
                "Stopped: a rename succeeded locally but its catalog update is pending. "
                "Retry it before continuing."
            )
        elif paused:
            message = (
                "Some approvals expired or the catalog changed. "
                "Refresh the previews and confirm again."
            )
        else:
            message = "Finished."
        self._set_busy(False, message)

    def _failed(self, error: str) -> None:
        self._set_busy(False, f"Unexpected error: {error}")

    def _close(self) -> None:
        self.reject()

    @override
    def reject(self) -> None:
        """Every way of closing (button, Esc, title bar) comes here."""
        if self.busy:
            QMessageBox.information(
                self, "Rename preview", "Wait for the current step to finish before closing."
            )
            return
        if any(i.state == "pending_report" for i in self.items):
            answer = QMessageBox.question(
                self,
                "Catalog update pending",
                "A file was renamed locally but the catalog has not recorded it. Closing loses the "
                "pending update. Close anyway?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        super().reject()
