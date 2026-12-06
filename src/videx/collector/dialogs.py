"""The collector's settings, and the review of proposed renames before any file is touched."""

import sys
from dataclasses import dataclass, fields
from pathlib import Path
from typing import override

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from videx.collector import links
from videx.collector.client import base_url
from videx.collector.system import DEFAULT_ARGUMENTS, DEFAULT_VIEWER, KeyStore
from videx.wire import RenameBlocked, RenamePlan, RenameReady, RenameUnchanged


@dataclass(slots=True)
class Settings:
    server: str = ""
    ffprobe: str = ""
    folders: str = ""  # Library folders searched for catalog files, one per line.
    viewer: str = ""
    arguments: str = ""
    subfolders: str = "true"  # Whether adding a folder includes its subfolders.

    @classmethod
    def load(cls) -> Settings:
        stored = QSettings()
        return cls(**{f.name: str(stored.value(f.name, f.default)) for f in fields(cls)})

    def save(self) -> None:
        stored = QSettings()
        for f in fields(self):
            stored.setValue(f.name, getattr(self, f.name))

    @property
    def library(self) -> list[Path]:
        return [Path(line.strip()) for line in self.folders.splitlines() if line.strip()]


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, keys: KeyStore, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.settings, self.keys = settings, keys
        self.server = QLineEdit(settings.server, placeholderText="http://catalog.local:8000")
        self.key = QLineEdit(keys.load(), echoMode=QLineEdit.EchoMode.Password)
        self.ffprobe = QLineEdit(settings.ffprobe, placeholderText="ffprobe (from PATH)")
        self.folders = QPlainTextEdit(settings.folders, placeholderText="One folder per line")
        self.viewer = QLineEdit(settings.viewer, placeholderText=DEFAULT_VIEWER)
        self.arguments = QLineEdit(settings.arguments, placeholderText=DEFAULT_ARGUMENTS)
        form = QFormLayout(self)
        form.addRow("Server address", self.server)
        form.addRow("API key", self.key)
        form.addRow("ffprobe", self.ffprobe)
        form.addRow("Library folders", self.folders)
        form.addRow("Compare with", self.viewer)
        form.addRow("Its arguments", self.arguments)
        if sys.platform == "win32":
            register = QPushButton("Open catalog links with this collector")
            register.clicked.connect(self._register)
            form.addRow("", register)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _register(self) -> None:
        try:
            links.register()
        except OSError as error:
            QMessageBox.warning(self, "Catalog links", f"Could not register: {error}")
            return
        QMessageBox.information(self, "Catalog links", "Catalog links now open this collector.")

    @override
    def accept(self) -> None:
        try:
            server = base_url(self.server.text()) if self.server.text().strip() else ""
        except ValueError as error:
            QMessageBox.warning(self, "Settings", str(error))
            return
        self.settings.server, self.settings.ffprobe = server, self.ffprobe.text().strip()
        self.settings.folders = self.folders.toPlainText()
        self.settings.viewer, self.settings.arguments = self.viewer.text(), self.arguments.text()
        self.settings.save()
        if self.key.text() != self.keys.load() and not self.keys.save(self.key.text()):
            QMessageBox.information(
                self,
                "Settings",
                "No credential store was found: the key lasts until you close the collector.",
            )
        super().accept()


class RenameDialog(QDialog):
    """Each proposed rename, ticked to do; blocked and unchanged ones are shown but not ticked."""

    def __init__(self, plans: list[tuple[str, RenamePlan]], parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Rename files")
        self.resize(900, 500)
        self.list = QListWidget()
        for name, plan in plans:
            item = QListWidgetItem(_describe(name, plan))
            ready = isinstance(plan, RenameReady)
            item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
                if ready
                else Qt.ItemFlag.NoItemFlags
            )
            item.setCheckState(Qt.CheckState.Checked if ready else Qt.CheckState.Unchecked)
            self.list.addItem(item)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel("Nothing is renamed until you confirm. A name is never overwritten.")
        )
        layout.addWidget(self.list)
        layout.addWidget(buttons)

    def chosen(self) -> list[int]:
        rows = range(self.list.count())
        return [i for i in rows if self.list.item(i).checkState() == Qt.CheckState.Checked]


def _describe(name: str, plan: RenamePlan) -> str:
    match plan:
        case RenameReady(new_filename=new, warnings=warnings):
            return "\n".join([f"{name}\n  → {new}", *(f"  ⚠ {w}" for w in warnings)])
        case RenameUnchanged():
            return f"{name}\n  already named as the catalog proposes"
        case RenameBlocked(reasons=reasons):
            return "\n".join([name, *(f"  ✕ {r}" for r in reasons)])
