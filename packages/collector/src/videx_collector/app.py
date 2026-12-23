"""Desktop application entry point."""

import sys
from pathlib import Path

from PySide6.QtCore import QStandardPaths, QTimer
from PySide6.QtWidgets import QApplication

from videx_collector.cache import HashCache
from videx_collector.links import is_link
from videx_collector.ui.desktop import app_icon, use_own_taskbar_button
from videx_collector.ui.instance import LinkServer, forward
from videx_collector.ui.main_window import MainWindow
from videx_collector.ui.tasks import collect_garbage_on_ui_thread


def main() -> int:
    # A catalog link (docs/DESIGN.md "Comparing local copies") goes to a running collector.
    link = next((arg for arg in sys.argv[1:] if is_link(arg)), None)
    use_own_taskbar_button()
    app = QApplication(sys.argv)
    app.setApplicationName("Videx Collector")
    app.setOrganizationName("Videx")
    app.setWindowIcon(app_icon())
    collect_garbage_on_ui_thread(app)
    if link is not None and forward(link):
        return 0
    data = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    cache = HashCache(Path(data) / "hash-cache.sqlite3") if data else None
    window = MainWindow(cache=cache)
    # Only the first collector receives links; one opened alongside it works as before.
    server = LinkServer(window.open_link, window)
    _ = server.listen()
    window.show()
    if link is not None:
        QTimer.singleShot(0, window, lambda: window.open_link(link))
    return app.exec()
