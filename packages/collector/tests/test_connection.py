"""The window's settings, and how it checks the server they name."""

import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from keyring.backends.fail import Keyring
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox

from qt_helpers import make_window, wait_until
from videx_collector.client import VidexClient
from videx_collector.comparing import CompareSettings
from videx_collector.credentials import KeyStore
from videx_collector.ui import connection, main_window
from videx_collector.ui.connection import Connection
from videx_collector.ui.main_window import MainWindow

pytestmark = pytest.mark.usefixtures("qapp")


def configured(tmp_path: Path, url: str = "http://videx.test") -> tuple[KeyStore, QSettings]:
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    settings.setValue("server_url", url)
    return KeyStore("k" * 40, Keyring()), settings


# ------------------------------------------------------------ checking the server


def test_settings_changed_during_a_check_are_checked_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    asked: list[str] = []

    def check(client: VidexClient) -> Connection:
        asked.append(client.base_url)
        _ = release.wait(5)
        return Connection("connected", client.base_url)

    monkeypatch.setattr(connection, "check_connection", check)
    window = MainWindow(*configured(tmp_path))
    wait_until(lambda: asked)
    window.settings.server_url = "http://other.test"
    window.server_status.check()  # Waits for the running check instead of starting a second one.
    assert asked == ["http://videx.test"]
    release.set()
    wait_until(lambda: window.server_status.connection is not None)
    assert asked == ["http://videx.test", "http://other.test"]
    assert window.server_status.toolTip().splitlines()[0] == "http://other.test"


def test_a_check_that_breaks_is_shown_as_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def check(_client: VidexClient) -> Connection:
        raise RuntimeError("boom")

    monkeypatch.setattr(connection, "check_connection", check)
    window = MainWindow(*configured(tmp_path))
    wait_until(lambda: window.server_status.connection is not None)
    assert "answering with errors" in window.server_status.text()
    assert window.server_status.toolTip().startswith("RuntimeError: boom\nChecked at ")
    assert window.server_status.checking is None


def test_an_unusable_address_is_not_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shown: list[str] = []

    def warn(_parent: object, _title: str, text: str) -> QMessageBox.StandardButton:
        shown.append(text)
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "warning", warn)
    window = MainWindow(*configured(tmp_path, "ftp://videx.test"))
    assert "Not reachable" in window.server_status.text()
    assert window.server_status.checking is None
    assert window.client() is None
    assert len(shown) == 1 and window.server_status.toolTip().startswith(shown[0])


@pytest.mark.parametrize("save", [True, False])
def test_the_settings_dialog_saves_and_checks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save: bool
) -> None:
    class Field:
        def __init__(self, text: str) -> None:
            self.text: Callable[[], str] = lambda: text

    compare = CompareSettings("vc", "{left} {right}", ["/videos"])
    given: list[object] = []

    class Dialog:
        url, ffprobe = Field(" http://new.test "), Field(" /opt/ffprobe ")

        def __init__(self, _parent: object, url: str, ffprobe: str, *_rest: object) -> None:
            given.append((url, ffprobe))

        def exec(self) -> bool:
            return save

        def compare_settings(self) -> CompareSettings:
            return compare

    def check(client: VidexClient) -> Connection:
        return Connection("connected", client.base_url)

    monkeypatch.setattr(connection, "check_connection", check)
    monkeypatch.setattr(main_window, "SettingsDialog", Dialog)
    window = MainWindow(*configured(tmp_path))
    wait_until(lambda: window.server_status.connection is not None)
    window.open_settings()
    assert given == [("http://videx.test", "")]
    assert window.server_status.connection is None and "Checking" in window.server_status.text()
    wait_until(lambda: window.server_status.connection is not None)
    url = "http://new.test" if save else "http://videx.test"
    assert window.server_label.text() == f"Server: {url} · key for this session only"
    assert window.server_status.toolTip().splitlines()[0] == url
    assert window.settings.ffprobe == ("/opt/ffprobe" if save else None)
    assert window.settings.compare == (compare if save else CompareSettings())


# ------------------------------------------------------------ stored settings


def test_unreadable_stored_settings_fall_back_to_defaults(tmp_path: Path) -> None:
    stored = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    for broken in ("[", '{"a": 1}'):
        stored.setValue("origin/recent", broken)
        stored.setValue("compare/folders", broken)
        window = MainWindow(KeyStore(backend=Keyring()), stored)
        assert window.recent_origins.stringList() == []
        assert window.settings.compare == CompareSettings()
    stored.setValue("origin/recent", '["a.org", 3, "b.org"]')
    stored.setValue("compare/folders", '["/v", null]')
    stored.setValue("compare/window", "nonsense")
    stored.setValue("origin/kind", "nonsense")
    stored.setValue("window/geometry", "nonsense")
    stored.setValue("server_url", 5)
    window = MainWindow(KeyStore(backend=Keyring()), stored)
    assert window.recent_origins.stringList() == ["a.org", "b.org"]
    assert window.settings.compare.folders == ["/v"]
    assert window.copies.windows.remembered is None
    assert window.origin_kind.currentIndex() == 0
    assert window.settings.server_url == ""


def test_settings_keep_their_stored_names_and_forms(tmp_path: Path) -> None:
    """A new version must read what an installed one stored."""
    window = make_window(tmp_path)
    window.subfolders.setChecked(True)
    window.read_outdated.setChecked(False)
    window.origin_kind.setCurrentIndex(window.origin_kind.findData("url"))
    window.settings.compare = CompareSettings("vc", "{right} {left}", ["/é"])
    for n in range(25):
        window.remember_origin(f"{n}.org")
    window.remember_origin("20.org")
    _ = window.close()
    stored = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    stored.sync()
    assert sorted(stored.allKeys()) == [
        "collect/read_outdated",
        "compare/arguments",
        "compare/folders",
        "compare/line_up",
        "compare/program",
        "include_subfolders",
        "origin/kind",
        "origin/recent",
        "window/geometry",
        "window/table_header",
    ]
    assert stored.value("include_subfolders") in (True, "true")
    assert stored.value("collect/read_outdated") in (False, "false")
    assert stored.value("origin/kind") == "url"
    assert stored.value("compare/program") == "vc"
    assert stored.value("compare/arguments") == "{right} {left}"
    assert stored.value("compare/folders") == '["/\\u00e9"]'
    recent = window.recent_origins.stringList()
    assert recent[:3] == ["20.org", "24.org", "23.org"] and len(recent) == 20
    reopened = make_window(tmp_path)
    assert reopened.recent_origins.stringList() == recent
    assert reopened.subfolders.isChecked() and not reopened.read_outdated.isChecked()


def test_the_last_folder_is_remembered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    starts: list[str] = []
    video = tmp_path / "videos" / "a.mkv"
    video.parent.mkdir()
    video.write_bytes(b"1")

    def files(_parent: object, _title: str, start: str, _filter: str) -> tuple[list[str], str]:
        starts.append(start)
        return [str(video)], ""

    def folder(_parent: object, _title: str, start: str) -> str:
        starts.append(start)
        return str(tmp_path)

    monkeypatch.setattr(main_window.QFileDialog, "getOpenFileNames", files)
    monkeypatch.setattr(main_window.QFileDialog, "getExistingDirectory", folder)
    window = make_window(tmp_path)
    window.add_files()
    window.add_folder()
    window.add_files()
    assert starts == ["", str(video.parent), str(tmp_path)]
    wait_until(lambda: window.adding is None)
    assert [i.path for i in window.items] == [video]
