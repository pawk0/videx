"""Desktop application entry point."""

import sys


def main() -> int:
    from PySide6.QtWidgets import QApplication

    from videx_collector.ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("Videx Collector")
    app.setOrganizationName("Videx")
    window = MainWindow()
    window.show()
    return app.exec()
