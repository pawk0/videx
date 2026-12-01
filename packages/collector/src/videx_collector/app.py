"""Desktop application entry point."""

import sys
from pathlib import Path


def main() -> int:
    from PySide6.QtCore import QStandardPaths
    from PySide6.QtWidgets import QApplication

    from videx_collector.cache import HashCache
    from videx_collector.ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("Videx Collector")
    app.setOrganizationName("Videx")
    data = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    cache = HashCache(Path(data) / "hash-cache.sqlite3") if data else None
    window = MainWindow(cache=cache)
    window.show()
    return app.exec()
