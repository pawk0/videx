"""Desktop application entry point."""

import sys


def main() -> int:
    from PySide6.QtWidgets import QApplication, QMainWindow

    app = QApplication(sys.argv)
    window = QMainWindow()
    window.setWindowTitle("Videx Collector")
    window.show()
    return app.exec()
