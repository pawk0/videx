import gc
import time
from pathlib import Path
from typing import cast

import pytest
from keyring.backends.fail import Keyring
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox

from videx_collector import app
from videx_collector.client import UncertainOutcome, VidexClient
from videx_collector.credentials import KeyStore
from videx_collector.hashing import HashResult, LocalSnapshot
from videx_collector.lifecycle import SavedFile
from videx_collector.renaming import RenameItem
from videx_collector.trashing import RejectedCheck
from videx_collector.ui import tasks
from videx_collector.ui.dialogs import RenameDialog, SettingsDialog
from videx_collector.ui.main_window import (
    VIDEO_FILE_FILTER,
    MainWindow,
    first_few,
    format_bytes,
    format_duration,
)
from videx_contracts.common import Fingerprint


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


def make_window(tmp_path: Path) -> MainWindow:
    _ = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    return MainWindow(KeyStore(backend=Keyring()), settings)


def test_sorted_rows_still_map_to_their_files(tmp_path: Path) -> None:
    for name in ("b.mkv", "a.mkv", "c.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    window.add_paths([tmp_path / "b.mkv", tmp_path / "a.mkv", tmp_path / "c.mkv"])
    window.items[2].state = "failed"
    window.refresh_table()
    window.table.sortByColumn(1, Qt.SortOrder.AscendingOrder)  # Status: failed first.
    window.table.selectRow(0)
    assert [i.path.name for i in window.selected_items()] == ["c.mkv"]
    window.table.sortByColumn(0, Qt.SortOrder.DescendingOrder)
    window.table.selectRow(0)
    assert [i.path.name for i in window.selected_items()] == ["c.mkv"]
    window.table.selectRow(2)
    window.remove_selected()
    assert sorted(i.path.name for i in window.items) == ["b.mkv", "c.mkv"]


def test_window_preferences_survive_a_restart(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    window.subfolders.setChecked(True)
    window.origin_kind.setCurrentIndex(window.origin_kind.findData("magnet"))
    window.remember_origin("example.org")
    window.close()
    reopened = make_window(tmp_path)
    assert reopened.subfolders.isChecked()
    assert reopened.origin_kind.currentData() == "magnet"
    assert reopened.recent_origins.stringList() == ["example.org"]


def test_closing_with_unconfirmed_saves_asks_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    window = make_window(tmp_path)
    window.add_paths([tmp_path])
    window.items[0].state = "uncertain"
    asked: list[str] = []

    def answer(*args: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", answer)
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and "not confirmed" in asked[0]


def test_formatting_helpers() -> None:
    assert format_bytes(512) == "512 B"
    assert format_bytes(4_200_000_000) == "4.2 GB"
    assert format_duration(42) == "42 s"
    assert format_duration(125) == "2 min 05 s"
    assert format_duration(3 * 3600 + 60) == "3 h 01 min"
    assert "*.mkv" in VIDEO_FILE_FILTER and "All files (*)" in VIDEO_FILE_FILTER
    assert first_few(["a", "b"]) == "a; b"
    assert first_few(["a", "b", "c", "d", "e"]) == "a; b; c (and 2 more)"


def test_fit_columns_resizes_to_contents(tmp_path: Path) -> None:
    (tmp_path / ("long " * 20 + ".mkv")).write_bytes(b"1")
    window = make_window(tmp_path)
    window.auto_size_columns = False  # As after restoring saved widths.
    window.add_paths([tmp_path])
    window.table.setColumnWidth(0, 20)
    window.fit_columns()
    assert window.table.columnWidth(0) > 100


def test_confirmed_trash_moves_rejected_files_and_drops_their_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = QApplication.instance() or QApplication([])
    gone, changed = tmp_path / "gone.mkv", tmp_path / "changed.mkv"
    for path in (gone, changed):
        path.write_bytes(b"1")
    trashed: list[Path] = []

    def trash(path: Path) -> bool:
        trashed.append(path)
        return True

    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    window = MainWindow(KeyStore(backend=Keyring()), settings, trash=trash)
    window.add_paths([gone, changed])
    snapshots = {p: LocalSnapshot.of(p) for p in (gone, changed)}
    changed.write_bytes(b"22")
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    check = RejectedCheck(
        rejected=[
            SavedFile(p, n, HashResult(fingerprint, snapshots[p]))
            for n, p in enumerate((gone, changed), 1)
        ],
        not_rejected=2,
    )

    def yes(*_args: object) -> QMessageBox.StandardButton:
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", yes)
    window.confirm_trash(check)
    assert trashed == [gone]
    assert [i.path for i in window.items] == [changed]
    assert "Moved 1 rejected file(s)" in window.status.text()
    assert "changed.mkv" in window.status.text()


class DownClient:
    def rename_preview(self, request: object) -> object:
        raise UncertainOutcome("down")


def test_rename_dialog_applies_worker_results_to_its_own_rows(tmp_path: Path) -> None:
    qt = QApplication.instance() or QApplication([])
    path = tmp_path / "a.mkv"
    path.write_bytes(b"1")
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    original = RenameItem(path, 1, HashResult(fingerprint, LocalSnapshot.of(path)))
    dialog = RenameDialog(None, cast(VidexClient, DownClient()), [original])
    deadline = time.monotonic() + 5
    while dialog.busy and time.monotonic() < deadline:
        qt.processEvents()
        time.sleep(0.01)
    [shown] = dialog.items
    assert shown is not original and original.state == "new"  # The worker had a copy.
    assert shown.state == "failed" and "down" in shown.message
    assert not dialog.busy


def test_reread_option_reaches_the_collect_job(tmp_path: Path) -> None:
    from videx_collector.cache import HashCache

    assert make_window(tmp_path).reread.isHidden()  # No cache: nothing to re-read.
    _ = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "ui2.ini"), QSettings.Format.IniFormat)
    cache = HashCache(tmp_path / "cache.sqlite3")
    window = MainWindow(KeyStore(backend=Keyring()), settings, cache=cache)
    assert not window.reread.isHidden() and not window.reread.isChecked()
    (tmp_path / "a.mkv").write_bytes(b"1")
    window.add_paths([tmp_path / "a.mkv"])
    window.reread.setChecked(True)
    _, job = window.batch.collect_job(window.ffprobe, [], window.cache, window.reread.isChecked())
    assert job.cache is cache and job.verify


class ClosingClient:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> ClosingClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


@pytest.mark.parametrize("fails", [False, True])
def test_background_work_frees_the_window_and_closes_its_client(
    tmp_path: Path, fails: bool
) -> None:
    qt = QApplication.instance() or QApplication([])
    window = make_window(tmp_path)
    client = ClosingClient()
    results: list[int] = []

    def work(given: VidexClient, _report: tasks.Report) -> int:
        assert given is client
        if fails:
            raise RuntimeError("boom")
        return 42

    window._run(cast(VidexClient, client), work, results.append, "Work stopped")  # pyrefly: ignore[protected-access]
    assert window.running and not window.collect_button.isEnabled()
    deadline = time.monotonic() + 5
    while window.running and time.monotonic() < deadline:
        qt.processEvents()
        time.sleep(0.01)
    assert not window.running and window.collect_button.isEnabled()
    assert client.closed
    if fails:
        assert results == [] and window.status.text() == "Work stopped: RuntimeError: boom"
    else:
        assert results == [42]
