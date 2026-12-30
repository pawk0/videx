"""The collector's stored settings, by name and type.

The API key is not among them: ``credentials.KeyStore`` keeps it in the system's store.
"""

import json
from typing import cast

from PySide6.QtCore import QByteArray, QSettings

from videx_collector.comparing import CompareSettings
from videx_collector.viewer_windows import Placement


class Settings:
    """Reads and writes ``store``. A value that is missing or unreadable reads as its default."""

    def __init__(self, store: QSettings) -> None:
        self.store = store

    # ------------------------------------------------------------ stored values

    def _text(self, key: str) -> str:
        value = self.store.value(key, "")
        return value if isinstance(value, str) else ""

    def _flag(self, key: str, default: bool) -> bool:
        value = self.store.value(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):  # INI files store booleans as text.
            return value.lower() == "true"
        return default

    def _texts(self, key: str) -> list[str]:
        try:
            values: object = json.loads(self._text(key) or "[]")
        except ValueError:
            return []
        if not isinstance(values, list):
            return []
        return [v for v in cast(list[object], values) if isinstance(v, str)]

    def _bytes(self, key: str) -> QByteArray | None:
        value = self.store.value(key)
        return value if isinstance(value, QByteArray) else None

    # ------------------------------------------------------------ server and programs

    @property
    def server_url(self) -> str:
        return self._text("server_url")

    @server_url.setter
    def server_url(self, url: str) -> None:
        self.store.setValue("server_url", url)

    @property
    def ffprobe(self) -> str | None:
        """The ffprobe to run; None for the one on PATH."""
        return self._text("ffprobe") or None

    @ffprobe.setter
    def ffprobe(self, path: str | None) -> None:
        self.store.setValue("ffprobe", path or "")

    @property
    def compare(self) -> CompareSettings:
        return CompareSettings(
            self._text("compare/program"),
            self._text("compare/arguments"),
            self._texts("compare/folders"),
            self._flag("compare/line_up", default=True),
        )

    @compare.setter
    def compare(self, compare: CompareSettings) -> None:
        self.store.setValue("compare/program", compare.program)
        self.store.setValue("compare/arguments", compare.arguments)
        self.store.setValue("compare/folders", json.dumps(compare.folders))
        self.store.setValue("compare/line_up", compare.line_up)

    # ------------------------------------------------------------ last choices

    @property
    def last_folder(self) -> str:
        """Where the file pickers open."""
        return self._text("last_folder")

    @last_folder.setter
    def last_folder(self, folder: str) -> None:
        self.store.setValue("last_folder", folder)

    @property
    def include_subfolders(self) -> bool:
        return self._flag("include_subfolders", default=False)

    @include_subfolders.setter
    def include_subfolders(self, include: bool) -> None:
        self.store.setValue("include_subfolders", include)

    @property
    def read_outdated(self) -> bool:
        return self._flag("collect/read_outdated", default=True)

    @read_outdated.setter
    def read_outdated(self, read: bool) -> None:
        self.store.setValue("collect/read_outdated", read)

    @property
    def origin_kind(self) -> str:
        return self._text("origin/kind")

    @origin_kind.setter
    def origin_kind(self, kind: str) -> None:
        self.store.setValue("origin/kind", kind)

    @property
    def recent_origins(self) -> list[str]:
        """The origins entered lately, newest first."""
        return self._texts("origin/recent")

    @recent_origins.setter
    def recent_origins(self, origins: list[str]) -> None:
        self.store.setValue("origin/recent", json.dumps(origins))

    # ------------------------------------------------------------ window positions

    @property
    def viewer_placement(self) -> Placement | None:
        """Where the comparison viewer's window was last."""
        return Placement.parse(self._text("compare/window"))

    @viewer_placement.setter
    def viewer_placement(self, placement: Placement) -> None:
        self.store.setValue("compare/window", placement.text())

    @property
    def window_geometry(self) -> QByteArray | None:
        return self._bytes("window/geometry")

    @window_geometry.setter
    def window_geometry(self, geometry: QByteArray) -> None:
        self.store.setValue("window/geometry", geometry)

    @property
    def table_header(self) -> QByteArray | None:
        return self._bytes("window/table_header")

    @table_header.setter
    def table_header(self, state: QByteArray) -> None:
        self.store.setValue("window/table_header", state)
