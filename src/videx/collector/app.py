"""The ``videx-collector`` command. A catalog link given on the command line goes to the
collector already running, if there is one; otherwise this one opens and handles it."""

import sys
from pathlib import Path

from PySide6.QtCore import QStandardPaths, QTimer
from PySide6.QtWidgets import QApplication

from videx.collector.cache import HashCache
from videx.collector.links import is_link
from videx.collector.system import LinkServer, collect_garbage_on_ui_thread, forward
from videx.collector.window import Window


def main() -> int:
    link = next((arg for arg in sys.argv[1:] if is_link(arg)), None)
    app = QApplication(sys.argv)
    app.setApplicationName("Videx Collector")
    app.setOrganizationName("Videx")
    collect_garbage_on_ui_thread(app)
    if link is not None and forward(link):
        return 0
    data = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    window = Window(HashCache(Path(data) / "hash-cache.sqlite3") if data else None)
    LinkServer(window.open_link, window).listen()
    window.show()
    if link is not None:
        QTimer.singleShot(0, window, lambda: window.open_link(link))
    return app.exec()
