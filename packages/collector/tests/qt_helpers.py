"""Shared helpers for collector tests that drive Qt (importable because tests/ is on pythonpath)."""

import time
from collections.abc import Callable
from pathlib import Path

import pytest
from keyring.backends.fail import Keyring
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from videx_collector.cache import HashCache
from videx_collector.credentials import KeyStore
from videx_collector.ui.main_window import MainWindow
from videx_collector.ui.tasks import collect_garbage_on_ui_thread


def qt_app() -> QApplication:
    """The process's QApplication, created on first use (Qt allows only one), collecting
    garbage on the UI thread as the collector does."""
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        collect_garbage_on_ui_thread(app)
        return app
    assert isinstance(app, QApplication)
    return app


def wait_until(condition: Callable[[], object], seconds: float = 5) -> None:
    """Run Qt's event loop until ``condition()`` is true; fail the test after ``seconds``."""
    app = qt_app()
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"Condition still false after {seconds} s")
        app.processEvents()
        time.sleep(0.01)  # Give worker threads and other processes a turn.


def make_window(
    tmp_path: Path, settings_file: str = "ui.ini", cache: HashCache | None = None
) -> MainWindow:
    """A main window with settings in ``tmp_path`` and no usable credential store."""
    _ = qt_app()
    settings = QSettings(str(tmp_path / settings_file), QSettings.Format.IniFormat)
    return MainWindow(KeyStore(backend=Keyring()), settings, cache=cache)


def add_files(window: MainWindow, paths: list[Path]) -> None:
    """Add ``paths`` to the window's list and wait until they are listed."""
    window.add_paths(paths)
    wait_until(lambda: window.adding is None)
