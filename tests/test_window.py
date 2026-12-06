"""The collector's window, dialogs and single instance, on Qt's offscreen platform."""

import time
from collections.abc import Callable, Iterator
from pathlib import Path

import keyring
import pytest
from keyring.backends.fail import Keyring as NoKeyring
from PySide6.QtCore import QCoreApplication, QSettings
from PySide6.QtWidgets import QApplication

from conftest import KEY
from videx.collector import rows, system
from videx.collector.cache import HashCache
from videx.collector.dialogs import RenameDialog, Settings
from videx.collector.system import KeyStore, LinkServer, forward
from videx.collector.window import Window
from videx.wire import RenameBlocked, RenamePlan, RenameReady, RenameUnchanged


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[QApplication]:
    """Settings in a temporary folder, no system credential store, and a unique socket."""
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path))
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    monkeypatch.setattr(system, "_socket_name", lambda: f"videx-test-{tmp_path.name}")
    previous = keyring.get_keyring()
    keyring.set_keyring(NoKeyring())
    instance = QApplication.instance()
    application = instance if isinstance(instance, QApplication) else QApplication([])
    yield application
    keyring.set_keyring(previous)


def _until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not done() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert done()


@pytest.fixture
def window(tmp_path: Path) -> Iterator[Window]:
    shown = Window(HashCache(tmp_path / "cache.sqlite3"))
    shown.settings.ffprobe = "/nonexistent/ffprobe"
    shown.settings.viewer = "/nonexistent/viewer"
    yield shown
    _until(lambda: not shown.busy)
    shown.close()
    shown.deleteLater()


def test_settings_and_keys() -> None:
    Settings(server="http://catalog.local", folders="/a\n\n /b \n").save()
    loaded = Settings.load()
    assert (loaded.server, loaded.library) == ("http://catalog.local", [Path("/a"), Path("/b")])
    keys = KeyStore()
    assert keys.load() == ""
    assert not keys.save(KEY)  # No credential store: kept for this session only.
    assert keys.load() == KEY


def test_rename_dialog(window: Window) -> None:
    plans: list[tuple[str, RenamePlan]] = [
        ("a.mkv", RenameReady(new_filename="b.mkv", warnings=["careful"])),
        ("c.mkv", RenameUnchanged(warnings=[])),
        ("d.mkv", RenameBlocked(reasons=["no"])),
    ]
    dialog = RenameDialog(plans, window)
    assert dialog.chosen() == [0]
    texts = [dialog.list.item(i).text() for i in range(3)]
    assert texts[0] == "a.mkv\n  → b.mkv\n  ⚠ careful"
    assert texts[2] == "d.mkv\n  ✕ no"


def test_one_instance_handles_links(window: Window) -> None:
    received: list[str] = []
    assert not forward("videx-collector://play?file=1")  # Nobody is listening yet.
    server = LinkServer(received.append, window)
    assert server.listen()
    assert not LinkServer(received.append, window).listen()  # The first one keeps it.
    assert forward("videx-collector://play?file=1")
    _until(lambda: received == ["videx-collector://play?file=1"])


def test_window_collects_and_compares(window: Window, server: str, tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir()
    for name in ("a.mkv", "b.mkv"):
        (media / name).write_bytes(name.encode() * 10)
    (media / "notes.txt").write_text("not a video")
    window.add([media, media / "a.mkv"])
    assert window.table.rowCount() == 2
    window.collect()  # No server set yet.
    assert "Settings" in window.message.text()

    window.settings.server, window.keys.session = server, KEY
    window.collect()
    _until(lambda: not window.busy)
    assert all(isinstance(r.state, rows.Saved) for r in window.rows)
    record = window.table.item(0, 3)
    assert record is not None
    assert record.text() == "#1 · unidentified · unreviewed"

    window.open_link("videx-collector://compare?left=1&right=2")
    _until(lambda: "viewer could not start" in window.message.text())
    window.play(media / "notes.txt")
    assert "not a video file" in window.message.text()
    window.open_link("videx-collector://bad")
    assert window.message.text() == "That link was not understood, so nothing was done."
    window.trash()
    _until(lambda: "No file in the list is rejected" in window.message.text())
    window.table.selectRow(0)
    window.remove()
    assert [r.path.name for r in window.rows] == ["b.mkv"]
    window.clear()
    assert window.table.rowCount() == 0
