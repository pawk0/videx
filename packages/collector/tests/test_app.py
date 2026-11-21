from PySide6.QtWidgets import QApplication, QMainWindow

from videx_collector import app


def test_entry_point_is_importable() -> None:
    assert callable(app.main)


def test_qt_widgets_load() -> None:
    _ = QApplication.instance() or QApplication([])
    window = QMainWindow()
    window.setWindowTitle("Videx Collector")
    assert window.windowTitle() == "Videx Collector"
