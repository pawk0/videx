import gc
import time
from pathlib import Path

import pytest
from keyring.backends.fail import Keyring
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QLineEdit

from videx_collector import app
from videx_collector.credentials import KeyStore
from videx_collector.ui import tasks
from videx_collector.ui.dialogs import SettingsDialog
from videx_collector.ui.main_window import MainWindow


def test_entry_point_is_importable() -> None:
    assert callable(app.main)


def test_main_window_lists_selected_files(tmp_path: Path) -> None:
    _ = QApplication.instance() or QApplication([])
    (tmp_path / "a.mkv").write_bytes(b"1")
    (tmp_path / "skip.txt").write_bytes(b"1")
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    window = MainWindow(KeyStore(backend=Keyring()), settings)
    window.add_paths([tmp_path])
    assert window.table.rowCount() == 1
    cell = window.table.item(0, 0)
    assert cell is not None and cell.text() == "a.mkv"
    assert (
        "session only" in window.server_label.text() or "no API key" in window.server_label.text()
    )


def test_settings_dialog_shows_saved_key_masked() -> None:
    _ = QApplication.instance() or QApplication([])
    keys = KeyStore(backend=Keyring())
    empty = SettingsDialog(None, "http://127.0.0.1:8000/", "", keys)
    assert empty.key.text() == ""
    _ = keys.save("s" * 40)
    dialog = SettingsDialog(None, "http://127.0.0.1:8000/", "", keys)
    assert dialog.key.text() == "s" * 40
    assert dialog.key.echoMode() == QLineEdit.EchoMode.Password


def test_background_task_results_reach_the_ui_after_garbage_collection() -> None:
    qt = QApplication.instance() or QApplication([])
    delivered: list[object] = []
    for i in range(20):
        _ = tasks.start(lambda _report, i=i: i, delivered.append, delivered.append)
        _ = gc.collect()
    deadline = time.monotonic() + 5
    while len(delivered) < 20 and time.monotonic() < deadline:
        qt.processEvents()
        _ = gc.collect()
        time.sleep(0.01)
    assert sorted(delivered, key=str) == sorted(range(20), key=str)


def test_batch_origin_is_validated_and_omits_empty_label(tmp_path: Path) -> None:
    _ = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    window = MainWindow(KeyStore(backend=Keyring()), settings)
    assert window.batch_origins() == []
    window.origin_kind.setCurrentIndex(window.origin_kind.findData("url"))
    window.origin_value.setText("  not a url ")
    with pytest.raises(ValueError, match="HTTP"):
        window.batch_origins()
    window.origin_value.setText(" https://example.com/x ")
    [origin] = window.batch_origins()
    assert origin.origin.value == "https://example.com/x"
    assert "label" not in origin.origin.model_fields_set
    assert origin.associate_filename
    window.origin_filenames.setChecked(False)
    window.origin_label.setText("Page")
    [origin] = window.batch_origins()
    assert origin.origin.label == "Page" and not origin.associate_filename
