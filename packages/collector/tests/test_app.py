import gc
import threading
import weakref
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from keyring.backends.fail import Keyring
from PySide6.QtCore import QPoint, QSettings, Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QDialogButtonBox,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QTableWidget,
)

from qt_helpers import add_files, make_window, wait_until
from videx_collector import app, batch
from videx_collector.batch import BatchProgress, Collected, CollectJob, FileChecking
from videx_collector.cache import HashCache
from videx_collector.client import UncertainOutcome, VidexClient
from videx_collector.collecting import CollectedFile, Selection, select
from videx_collector.credentials import KeyStore
from videx_collector.hashing import HashResult, LocalSnapshot
from videx_collector.lifecycle import SavedFile
from videx_collector.links import play_link
from videx_collector.renaming import RenameItem
from videx_collector.trashing import RejectedCheck
from videx_collector.ui import connection, main_window, tasks
from videx_collector.ui.connection import check_connection
from videx_collector.ui.desktop import TRASH_NAME, VIDEO_FILE_FILTER, app_icon
from videx_collector.ui.dialogs import (
    RenameDialog,
    ReviewDialog,
    SettingsDialog,
    field_label,
    format_value,
)
from videx_collector.ui.main_window import MainWindow
from videx_collector.ui.rows import known_assessment, video_cell
from videx_collector.ui.server import checks_mismatch, server_summary
from videx_collector.ui.text import first_few, format_bytes, format_duration
from videx_contracts.api.previews import (
    CollectionResult,
    Conflict,
    PreviewEnvelope,
    RenamePreviewRequest,
)
from videx_contracts.api.resources import FileSummary, IdentificationResult, ServerInfo
from videx_contracts.common import MAX_BATCH_ITEMS, UNKNOWN_TECHNICAL, Fingerprint
from videx_contracts.detections import PROBE_CHECKS_VERSION, READ_CHECKS_VERSION

pytestmark = pytest.mark.usefixtures("qapp")


def test_entry_point_is_importable() -> None:
    assert callable(app.main)


def test_app_icon_has_sizes_for_title_bar_and_taskbar() -> None:
    sizes = {size.width() for size in app_icon().availableSizes()}
    assert {16, 24, 32, 48, 256} <= sizes


def test_main_window_lists_selected_files(tmp_path: Path) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    (tmp_path / "skip.txt").write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    assert window.table.rowCount() == 1
    cell = window.table.item(0, 0)
    assert cell is not None and cell.text() == "a.mkv"
    assert (
        "session only" in window.server_label.text() or "no API key" in window.server_label.text()
    )


def test_settings_dialog_shows_saved_key_masked() -> None:
    keys = KeyStore(backend=Keyring())
    empty = SettingsDialog(None, "http://127.0.0.1:8000/", "", keys)
    assert empty.key.text() == ""
    _ = keys.save("s" * 40)
    dialog = SettingsDialog(None, "http://127.0.0.1:8000/", "", keys)
    assert dialog.key.text() == "s" * 40
    assert dialog.key.echoMode() == QLineEdit.EchoMode.Password


def test_settings_dialog_shows_the_collector_version() -> None:
    dialog = SettingsDialog(None, "", "", KeyStore(backend=Keyring()))
    assert dialog.version.text() == f"Videx Collector {version('videx-collector')}"


OLDEST_SERVER_INFO: dict[str, object] = {  # From a server up to 0.18.0.
    "api_version": "1",
    "server_time": "2026-11-14T12:00:00.000000Z",
    "hash_algorithms": ["blake3"],
    "preview_ttl_seconds": 1800,
    "receipt_retention": "indefinite",
}
OLDER_SERVER_INFO: dict[str, object] = {  # From 0.19.0, with one version for all checks.
    **OLDEST_SERVER_INFO,
    "server_version": "0.19.0",
    "detector_version": 7,
    "max_batch_items": 100,
}
SERVER_INFO: dict[str, object] = {
    **OLDER_SERVER_INFO,
    "server_version": "0.20.0",
    "detector_version": 8,
    "probe_checks_version": PROBE_CHECKS_VERSION,
    "read_checks_version": READ_CHECKS_VERSION,
}


def server_info(base: dict[str, object], **changes: object) -> ServerInfo:
    return ServerInfo.model_validate({**base, **changes}, strict=False)


def test_server_summary_names_the_version_and_any_checks_mismatch() -> None:
    info = server_info(SERVER_INFO)
    assert checks_mismatch(info) is None
    assert server_summary(info).startswith("Videx Server 0.20.0. Server time 2026-11-14")
    newer = server_info(SERVER_INFO, probe_checks_version=PROBE_CHECKS_VERSION + 1)
    assert server_summary(newer).startswith(
        "The server expects newer detected-issue checks than this collector runs (probe "
        f"checks: version {PROBE_CHECKS_VERSION + 1} on the server, {PROBE_CHECKS_VERSION} "
        "here): upgrade the collector"
    )
    behind = server_info(SERVER_INFO, read_checks_version=READ_CHECKS_VERSION - 1)
    assert checks_mismatch(behind) == (
        "This collector runs newer detected-issue checks than the server knows (read checks: "
        f"version {READ_CHECKS_VERSION - 1} on the server, {READ_CHECKS_VERSION} here): upgrade "
        "the server, or it may reject issues it does not know."
    )
    both = server_info(
        SERVER_INFO,
        probe_checks_version=PROBE_CHECKS_VERSION + 1,
        read_checks_version=READ_CHECKS_VERSION - 1,
    )
    assert "upgrade the collector" in (checks_mismatch(both) or "")
    assert "upgrade the server" in (checks_mismatch(both) or "")
    # Servers from before the split refuse the sets this collector sends.
    older = server_summary(server_info(OLDER_SERVER_INFO))
    assert older.startswith(
        "The server is older than this collector's detected-issue checks and refuses the files "
        "it saves: upgrade the server. Videx Server 0.19.0."
    )
    oldest = server_summary(server_info(OLDEST_SERVER_INFO))
    assert "upgrade the server. The server does not report its version" in oldest


def answering(status: int, body: object) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/server-info"
        return httpx.Response(status, json=body)

    return httpx.Client(transport=httpx.MockTransport(handle))


def unreachable() -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    return httpx.Client(transport=httpx.MockTransport(handle))


def error(code: str) -> dict[str, object]:
    body: dict[str, object] = {"code": code, "message": "No.", "details": {}, "retryable": False}
    return {"error": body, "request_id": "r1"}


@pytest.mark.parametrize(
    ("http", "state"),
    [
        (lambda: answering(200, SERVER_INFO), "connected"),
        (lambda: answering(200, OLDER_SERVER_INFO), "mismatched"),
        (lambda: answering(200, OLDEST_SERVER_INFO), "mismatched"),
        (lambda: answering(200, {**SERVER_INFO, "added_later": [1]}), "connected"),
        (lambda: answering(200, {**SERVER_INFO, "read_checks_version": 999}), "mismatched"),
        (lambda: answering(401, error("invalid_credentials")), "rejected"),
        (lambda: answering(500, error("internal_error")), "failing"),
        (lambda: answering(200, {"unexpected": True}), "failing"),
        (unreachable, "unreachable"),
    ],
)
def test_server_checks_tell_reachable_from_rejected_and_unreachable(http: Any, state: str) -> None:
    with VidexClient("http://videx.test", "k" * 40, http=http()) as client:
        assert check_connection(client).state == state


def test_main_window_shows_whether_the_server_is_reachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = [200]
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        status = answers[0]
        info = {**SERVER_INFO, "max_batch_items": 7}
        body = info if status == 200 else error("invalid_credentials")
        return httpx.Response(status, json=body)

    def fake_client(
        url: str, key: str, timeout: httpx.Timeout | None = None, batch_limit: int | None = None
    ) -> VidexClient:
        del timeout
        http = httpx.Client(transport=httpx.MockTransport(handle))
        return VidexClient(url, key, http=http, batch_limit=batch_limit)

    monkeypatch.setattr(connection, "VidexClient", fake_client)
    window = make_window(tmp_path)
    assert window.server_status.text() == ""  # Not configured: nothing to check.
    assert asked == []
    window.settings.server_url = "http://videx.test"
    _ = window.keys.save("k" * 40)
    window.server_status.check()
    assert "Checking" in window.server_status.text()
    wait_until(lambda: window.server_status.connection is not None)
    assert "Connected" in window.server_status.text()
    assert "Videx Server 0.20.0. Server time" in window.server_status.toolTip()
    assert asked == ["http://videx.test/api/v1/server-info"]
    client = window.client()
    assert client is not None and client.batch_limit == 7  # The server's limit, unasked.

    answers[0] = 401
    window.server_status.check()
    wait_until(lambda: window.server_status.checking is None)
    assert "API key rejected" in window.server_status.text()


def test_background_task_results_reach_the_ui_after_garbage_collection() -> None:
    delivered: list[object] = []
    for i in range(20):
        _ = tasks.start(lambda _report, i=i: i, delivered.append, delivered.append)
    # One full collection while the results are still queued is the case that matters;
    # collecting on every turn of the wait made this test take seconds in a full run.
    _ = gc.collect()
    wait_until(lambda: len(delivered) == 20)
    assert sorted(delivered, key=str) == sorted(range(20), key=str)


def test_garbage_is_collected_on_the_ui_thread_only() -> None:
    # Automatic collection would run on whichever thread allocates when one is due, and a
    # Qt object freed by a worker thread crashes the UI thread later.
    freed: list[str] = []

    class Cycle:
        def __init__(self) -> None:
            self.cycle = [self]

        def __del__(self) -> None:
            freed.append(threading.current_thread().name)

    _ = Cycle()
    allocations = gc.get_threshold()[0] * 3
    done: list[object] = []
    _ = tasks.start(lambda _report: len([[] for _ in range(allocations)]), done.append, done.append)
    wait_until(lambda: done)
    _ = gc.collect()
    assert freed == [threading.main_thread().name]
    assert not gc.isenabled()


def test_batch_origin_is_validated_and_omits_empty_label(tmp_path: Path) -> None:
    window = make_window(tmp_path)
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


def test_sorted_rows_still_map_to_their_files(tmp_path: Path) -> None:
    for name in ("b.mkv", "a.mkv", "c.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path / "b.mkv", tmp_path / "a.mkv", tmp_path / "c.mkv"])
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


def test_clearing_the_sort_restores_the_collecting_order(tmp_path: Path) -> None:
    for name in ("b.mkv", "a.mkv", "c.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path / "b.mkv", tmp_path / "a.mkv", tmp_path / "c.mkv"])
    window.show()
    header = window.table.horizontalHeader()

    def click_file_header() -> list[str]:
        spot = QPoint(header.sectionViewportPosition(0) + 30, header.height() // 2)
        QTest.mouseClick(
            header.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot
        )
        cells = [window.table.item(row, 0) for row in range(window.table.rowCount())]
        return [cell.text() for cell in cells if cell is not None]

    for _ in range(2):  # The names still sort as names afterwards.
        assert click_file_header() == ["a.mkv", "b.mkv", "c.mkv"]
        assert click_file_header() == ["c.mkv", "b.mkv", "a.mkv"]
        window.table.selectRow(0)
        assert click_file_header() == ["b.mkv", "a.mkv", "c.mkv"]
        assert header.sortIndicatorSection() == -1
        assert [i.path.name for i in window.selected_items()] == ["c.mkv"]


def test_results_redraw_only_their_rows_together(tmp_path: Path) -> None:
    for name in ("b.mkv", "a.mkv", "c.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path / "b.mkv", tmp_path / "a.mkv", tmp_path / "c.mkv"])
    window.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)  # a, b, c
    untouched = window.table.item(1, 0)
    for original in (window.items[1], window.items[2]):  # a and c
        updated = CollectedFile(original.path)
        updated.move_to("failed", "Could not read the file")
        window.batch.replace(original, updated)
        window.redraw_later(updated)
    status = window.table.item(0, 1)
    assert status is not None and status.text() == "Queued"  # Not drawn one by one.
    wait_until(lambda: not window.changed)
    statuses = [cell.text() for r in range(3) if (cell := window.table.item(r, 1)) is not None]
    assert statuses == ["Failed", "Queued", "Failed"]
    assert window.table.item(1, 0) is untouched  # b's row was left as it was.
    window.table.selectRow(2)
    assert [i.path.name for i in window.selected_items()] == ["c.mkv"]


def test_details_read_as_sentences(tmp_path: Path) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path / "a.mkv"])
    item = window.items[0]
    item.move_to("saved", "Added to the catalog")
    item.warnings += ["Detected: The file has no audio track.", "Inspection failed: no ffprobe"]
    window.refresh_table()
    details = window.table.item(0, 5)
    assert details is not None
    assert details.text() == (
        "Added to the catalog. Detected: The file has no audio track. Inspection failed: no "
        "ffprobe."
    )
    assert details.toolTip().split("\n") == [
        "Added to the catalog.",
        "Detected: The file has no audio track.",
        "Inspection failed: no ffprobe.",
    ]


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
    add_files(window, [tmp_path])
    window.items[0].state = "uncertain"
    asked: list[str] = []

    def answer(*args: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", answer)
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and "not confirmed" in asked[0]


class RunningWork:
    """Work a window runs, as an unfinished save would, until ``release`` is set."""

    def __init__(
        self, window: MainWindow, error: Exception | None = None, saving: bool = False
    ) -> None:
        self.release = threading.Event()
        self.error = error
        self.done: list[None] = []
        client = VidexClient("http://127.0.0.1:1/", "k" * 40)
        window._run(  # pyrefly: ignore[protected-access]
            client, self.work, self.done.append, "Stopped", saving=saving
        )

    def work(self, _client: VidexClient, _report: tasks.Report) -> None:
        assert self.release.wait(5)
        if self.error is not None:
            raise self.error


def answer_yes(monkeypatch: pytest.MonkeyPatch, meanwhile: Callable[[], None]) -> list[str]:
    """Answer Yes to every question after ``meanwhile()``; the texts asked are added to the
    list returned."""
    asked: list[str] = []

    def answer(*args: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        meanwhile()
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", answer)
    return asked


@pytest.mark.parametrize("error", [None, RuntimeError("no answer")])
def test_closing_while_work_runs_keeps_the_window_responsive_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    window = make_window(tmp_path)
    window.show()
    running = RunningWork(window, error)
    asked = answer_yes(monkeypatch, lambda: None)
    assert not window.close()  # Returns at once, with the work still running.
    assert window.cancel_event.is_set() and window.status.text() == "Stopping…"
    assert not window.close() and len(asked) == 1  # Closing again neither asks nor closes.
    assert not window.table.isEnabled() and not window.acceptDrops()
    window.open_link(play_link(1))
    assert window.copies.lookup is None and window.copies.status.text() == ""
    ticks: list[None] = []
    QTimer.singleShot(0, lambda: ticks.append(None))
    wait_until(lambda: ticks)
    assert window.isVisible() and window.running
    running.release.set()
    wait_until(lambda: not window.isVisible())
    assert not window.running and len(asked) == 1
    assert running.done == ([] if error else [None])


def test_closing_gives_up_on_work_that_does_not_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = make_window(tmp_path)
    window.show()
    window.stop_timer.setInterval(20)
    running = RunningWork(window)
    asked = answer_yes(monkeypatch, lambda: None)
    assert not window.close()
    wait_until(lambda: not window.isVisible())
    assert window.running and len(asked) == 1
    running.release.set()
    wait_until(lambda: not window.running)


def answer_in_turn(monkeypatch: pytest.MonkeyPatch, *answers: bool) -> list[str]:
    """Answer each question with the next of ``answers``; the texts asked are added to the
    list returned."""
    asked: list[str] = []
    left = iter(answers)

    def answer(*args: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        return QMessageBox.StandardButton.Yes if next(left) else QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", answer)
    return asked


@pytest.mark.parametrize("leave", [True, False])
def test_closing_asks_when_the_save_in_progress_is_not_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leave: bool
) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    window = make_window(tmp_path)
    window.show()
    add_files(window, [tmp_path])
    sending, release = threading.Event(), threading.Event()

    def unanswered(
        _client: VidexClient,
        job: CollectJob,
        emit: Callable[[object], None],
        _cancelled: Callable[[], bool],
    ) -> None:
        item = CollectedFile(job.paths[0])
        sending.set()
        assert release.wait(5)
        item.move_to("uncertain", "The save is not confirmed; retry it.")
        emit(Collected(0, item))

    monkeypatch.setattr(main_window, "collect_batch", unanswered)
    monkeypatch.setattr(window, "client", ClosingClient)
    asked = answer_in_turn(monkeypatch, True, leave)
    window.collect()
    assert sending.wait(5)
    assert not window.close()
    window.setWindowState(Qt.WindowState.WindowMinimized)
    release.set()
    wait_until(lambda: len(asked) == 2 and not window.stop_timer.isActive())
    assert "has not confirmed saving 1 file" in asked[1]
    assert window.isVisible() is not leave
    if leave:
        return
    # The window is usable again, and the file can be retried.
    assert not window.isMinimized() and window.acceptDrops()
    assert window.table.isEnabled() and window.collect_button.isEnabled()
    assert [i.state for i in window.items] == ["uncertain"]
    assert window.status.text().startswith("Cancelled. ")
    assert not window.stopping
    asked = answer_in_turn(monkeypatch, True)
    assert window.close() and len(asked) == 1  # Closing later asks as usual.


@pytest.mark.parametrize("leave", [True, False])
def test_closing_asks_when_a_save_may_still_be_in_progress_after_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leave: bool
) -> None:
    window = make_window(tmp_path)
    window.show()
    window.stop_timer.setInterval(20)
    running = RunningWork(window, saving=True)
    asked = answer_in_turn(monkeypatch, True, leave)
    assert not window.close()
    wait_until(lambda: len(asked) == 2)
    assert "a save in progress may not be confirmed" in asked[1]
    assert window.running and window.isVisible() is not leave
    if not leave:
        assert window.table.isEnabled() and window.status.text() == "Cancelling…"
        assert not window.cancel_button.isEnabled() and not window.collect_button.isEnabled()
    running.release.set()
    wait_until(lambda: not window.running)
    assert len(asked) == 2 and window.isVisible() is not leave


def test_checking_for_rejected_files_asks_nothing_while_closing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = make_window(tmp_path)
    window.stopping = True
    asked = answer_in_turn(monkeypatch)
    window.confirm_trash(RejectedCheck(errors=["a.mkv: no answer"]))
    assert asked == [] and window.status.text() == ""


def test_closing_at_once_when_the_work_ends_during_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = make_window(tmp_path)
    window.show()
    running = RunningWork(window)

    def end_work() -> None:
        running.release.set()
        wait_until(lambda: not window.running)

    _ = answer_yes(monkeypatch, end_work)
    assert window.close() and not window.isVisible()
    assert running.done == [None]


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
    add_files(window, [tmp_path])
    window.table.setColumnWidth(0, 20)
    window.fit_columns()
    assert window.table.columnWidth(0) > 100


def test_confirmed_trash_moves_rejected_files_and_drops_their_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone, changed = tmp_path / "gone.mkv", tmp_path / "changed.mkv"
    for path in (gone, changed):
        path.write_bytes(b"1")
    trashed: list[Path] = []

    def trash(path: Path) -> bool:
        trashed.append(path)
        return True

    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    window = MainWindow(KeyStore(backend=Keyring()), settings, trash=trash)
    add_files(window, [gone, changed])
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

    asked = answer_yes(monkeypatch, lambda: None)
    window.confirm_trash(check)
    wait_until(lambda: not window.running)
    assert asked[0].startswith(f"Move 2 rejected files (2 B) to the {TRASH_NAME}?")
    assert trashed == [gone]
    assert [i.path for i in window.items] == [changed]
    assert "Moved 1 rejected file " in window.status.text()
    assert "changed.mkv" in window.status.text()


def test_confirmed_duplicates_go_to_the_trash_and_one_copy_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second, other = tmp_path / "a.mkv", tmp_path / "b.mkv", tmp_path / "c.mkv"
    trashed: list[Path] = []

    def trash(path: Path) -> bool:
        trashed.append(path)
        return True

    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    window = MainWindow(KeyStore(backend=Keyring()), settings, trash=trash)
    for path, digit, file_id in ((first, "a", 1), (second, "a", 1), (other, "b", 2)):
        path.write_bytes(b"1")
        fingerprint = Fingerprint(hash_algorithm="blake3", full_hash=digit * 64, byte_size=1)
        item = CollectedFile(path, hashed=HashResult(fingerprint, LocalSnapshot.of(path)))
        item.result = CollectionResult.model_validate(
            {"file_id": file_id, "created": True, "revision": 1}, strict=False
        )
        item.move_to("saved", "")
        window.batch.items.append(item)
    window.refresh_table()
    asked: list[str] = []

    def answer(button: QMessageBox.StandardButton) -> object:
        def ask(_parent: object, _title: str, text: str) -> QMessageBox.StandardButton:
            asked.append(text)
            return button

        return ask

    monkeypatch.setattr(QMessageBox, "question", answer(QMessageBox.StandardButton.No))
    window.trash_duplicates()
    assert asked[-1].startswith(f"Move 1 duplicate file (1 B) to the {TRASH_NAME}?")
    assert "b.mkv  (kept: a.mkv)" in asked[-1] and "c.mkv" not in asked[-1]
    assert trashed == [] and window.status.text() == "Nothing moved."

    monkeypatch.setattr(QMessageBox, "question", answer(QMessageBox.StandardButton.Yes))
    window.duplicates_button.click()
    wait_until(lambda: not window.running)
    assert trashed == [second]
    assert [i.path for i in window.items] == [first, other]
    assert window.status.text() == f"Moved 1 duplicate file to the {TRASH_NAME}."

    window.duplicates_button.click()
    assert window.status.text() == "No duplicates among the collected files."


class ClosingClient:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> ClosingClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class HistoryClient(ClosingClient):
    """Answers the names a file had, or fails, noting which thread asked."""

    def __init__(self, answer: list[str] | Exception) -> None:
        super().__init__()
        self.answer = answer
        self.release = threading.Event()
        self.on_ui_thread: list[bool] = []

    def restorable_filenames(self, file_id: int) -> list[str]:
        assert file_id == 1
        self.on_ui_thread.append(threading.current_thread() is threading.main_thread())
        assert self.release.wait(5)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize(
    ("answer", "chosen", "shown"),
    [
        (["now.mkv", "old.mkv", "older.mkv"], True, []),
        (["now.mkv", "old.mkv", "older.mkv"], False, []),
        (["now.mkv"], True, ["This file has no other names in its rename history."]),
        (UncertainOutcome("no answer"), True, ["Could not load rename history: no answer"]),
    ],
)
def test_previous_names_are_loaded_off_the_ui_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: list[str] | Exception,
    chosen: bool,
    shown: list[str],
) -> None:
    path = tmp_path / "now.mkv"
    path.write_bytes(b"1")
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    item = CollectedFile(path, hashed=HashResult(fingerprint, LocalSnapshot.of(path)))
    item.result = CollectionResult.model_validate(
        {"file_id": 1, "created": True, "revision": 1}, strict=False
    )
    item.move_to("saved", "")
    window = make_window(tmp_path)
    window.items.append(item)
    window.refresh_table()
    window.table.selectRow(0)
    clients: list[HistoryClient] = []

    def client() -> HistoryClient:
        clients.append(HistoryClient(answer))
        return clients[-1]

    said: list[str] = []

    def say(_parent: object, _title: str, text: str) -> QMessageBox.StandardButton:
        said.append(text)
        return QMessageBox.StandardButton.Ok

    offered: list[list[str]] = []

    def choose(
        _parent: object, _title: str, _text: str, names: list[str], *_args: object
    ) -> tuple[str, bool]:
        offered.append(names)
        return names[1], chosen

    renamed: list[tuple[str | None, bool]] = []

    def run_renames(client: HistoryClient, items: list[RenameItem]) -> None:
        renamed.extend((i.restore_filename, client.closed) for i in items)

    monkeypatch.setattr(window, "client", client)
    monkeypatch.setattr(QMessageBox, "information", say)
    monkeypatch.setattr(QMessageBox, "warning", say)
    monkeypatch.setattr(QInputDialog, "getItem", choose)
    monkeypatch.setattr(window, "_run_renames", run_renames)
    window.restore_button.click()  # Returns while the server has yet to answer.
    assert window.running and not window.restore_button.isEnabled()
    assert window.status.text() == "Loading the previous names of now.mkv…"
    clients[0].release.set()
    wait_until(lambda: not window.running)
    assert clients[0].on_ui_thread == [False]
    assert said == shown and window.status.text() == ""
    assert offered == ([] if shown else [["old.mkv", "older.mkv"]])
    # With an open client, not the closed one that loaded the names.
    assert renamed == ([("older.mkv", False)] if chosen and not shown else [])
    assert all(c.closed for c in clients)


class DownClient:
    batch_limit = MAX_BATCH_ITEMS

    def rename_previews(self, _requests: object) -> object:
        raise UncertainOutcome("down")


def test_rename_dialog_applies_worker_results_to_its_own_rows(tmp_path: Path) -> None:
    path = tmp_path / "a.mkv"
    path.write_bytes(b"1")
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    original = RenameItem(path, 1, HashResult(fingerprint, LocalSnapshot.of(path)))
    dialog = RenameDialog(None, cast(VidexClient, DownClient()), [original])
    wait_until(lambda: not dialog.busy)
    [shown] = dialog.items
    assert shown is not original and original.state == "new"  # The worker had a copy.
    assert shown.state == "failed" and "down" in shown.message
    assert not dialog.busy


class ReadyClient:
    batch_limit = MAX_BATCH_ITEMS

    def rename_previews(self, requests: list[RenamePreviewRequest]) -> list[PreviewEnvelope]:
        return [self.rename_preview(r) for r in requests]

    def rename_preview(self, request: RenamePreviewRequest) -> PreviewEnvelope:
        now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
        new = request.current_filename.replace(".mkv", " [vx-v1-aaaaaaaa].mkv")
        return PreviewEnvelope(
            action="rename",
            status="ready",
            issued_at=now,
            expires_at=now,
            preview_token="t",  # noqa: S106 — a placeholder the fake client never checks.
            proposal={"new_filename": new},
            conflicts=[],
            warnings=[],
        )


def test_rename_dialog_fits_columns_once_per_step_not_per_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fitting every column on each row update made previewing a long batch quadratic."""
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    items: list[RenameItem] = []
    for n in range(20):
        path = tmp_path / f"{n}.mkv"
        path.write_bytes(b"1")
        items.append(RenameItem(path, n + 1, HashResult(fingerprint, LocalSnapshot.of(path))))
    fits: list[None] = []
    original = QTableWidget.resizeColumnsToContents

    def counting(table: QTableWidget) -> None:
        fits.append(None)
        original(table)

    monkeypatch.setattr(QTableWidget, "resizeColumnsToContents", counting)
    dialog = RenameDialog(None, cast(VidexClient, ReadyClient()), items)
    wait_until(lambda: not dialog.busy)
    assert all(i.state == "ready" for i in dialog.items)
    cell = dialog.table.item(19, 1)
    assert cell is not None and cell.text() == "19 [vx-v1-aaaaaaaa].mkv"
    assert len(fits) <= 3  # Opening, starting the step, and finishing it.


def test_rename_dialog_shows_progress_while_previewing(tmp_path: Path) -> None:
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    items: list[RenameItem] = []
    for n in range(3):
        path = tmp_path / f"{n}.mkv"
        path.write_bytes(b"1")
        items.append(RenameItem(path, n + 1, HashResult(fingerprint, LocalSnapshot.of(path))))
    dialog = RenameDialog(None, cast(VidexClient, ReadyClient()), items)
    assert dialog.progress.isVisibleTo(dialog) and dialog.progress.maximum() == 3
    assert dialog.status.text() == "Fetching previews: 0 of 3…"
    seen: list[int] = []
    dialog.progress.valueChanged.connect(seen.append)
    wait_until(lambda: not dialog.busy)
    assert seen == [1, 2, 3]
    assert not dialog.progress.isVisibleTo(dialog)
    assert dialog.status.text().startswith("3 files ready")


def test_reread_option_reaches_the_collect_job(tmp_path: Path) -> None:
    assert make_window(tmp_path).reread.isHidden()  # No cache: nothing to re-read.
    cache = HashCache(tmp_path / "cache.sqlite3")
    window = make_window(tmp_path, "ui2.ini", cache)
    assert not window.reread.isHidden() and not window.reread.isChecked()
    (tmp_path / "a.mkv").write_bytes(b"1")
    add_files(window, [tmp_path / "a.mkv"])
    window.reread.setChecked(True)
    _, job = window.batch.collect_job(
        window.settings.ffprobe, [], window.cache, window.reread.isChecked()
    )
    assert job.cache is cache and job.verify


def test_read_outdated_option_is_remembered_and_reaches_the_collect_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert make_window(tmp_path).read_outdated.isHidden()  # No cache: nothing to re-read.
    cache = HashCache(tmp_path / "cache.sqlite3")
    window = make_window(tmp_path, "ui2.ini", cache)
    assert not window.read_outdated.isHidden() and window.read_outdated.isChecked()
    (tmp_path / "a.mkv").write_bytes(b"1")
    add_files(window, [tmp_path / "a.mkv"])
    jobs: list[CollectJob] = []

    def collect_batch(_client: object, job: CollectJob, *_args: object) -> None:
        jobs.append(job)

    monkeypatch.setattr(main_window, "collect_batch", collect_batch)
    monkeypatch.setattr(window, "client", ClosingClient)
    window.collect()
    wait_until(lambda: not window.running)
    window.read_outdated.setChecked(False)
    window.collect()
    wait_until(lambda: not window.running)
    assert [job.read_outdated for job in jobs] == [True, False]
    assert not make_window(tmp_path, "ui2.ini", cache).read_outdated.isChecked()
    # Re-reading every file covers the outdated ones, so the option waits until it is off.
    window.reread.setChecked(True)
    assert not window.read_outdated.isEnabled()
    window.reread.setChecked(False)
    assert window.read_outdated.isEnabled()


@pytest.mark.parametrize("fails", [False, True])
def test_background_work_frees_the_window_and_closes_its_client(
    tmp_path: Path, fails: bool
) -> None:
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
    wait_until(lambda: not window.running)
    assert window.collect_button.isEnabled()
    assert client.closed
    if fails:
        assert results == [] and window.status.text() == "Work stopped: RuntimeError: boom"
    else:
        assert results == [42]


@pytest.mark.parametrize("action", ["clear", "remove"])
def test_dropping_unconfirmed_saves_from_the_list_asks_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    for name in ("a.mkv", "b.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    asked: list[str] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]

    def answer(*args: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        return answers[len(asked) - 1]

    monkeypatch.setattr(QMessageBox, "question", answer)

    def drop() -> None:
        if action == "clear":
            window.clear()
        else:
            window.table.selectAll()
            window.remove_selected()

    window.items[0].state = "uncertain"
    drop()  # Declined: nothing is dropped.
    assert len(window.items) == 2 and "has not confirmed saving 1 file." in asked[0]
    drop()
    assert window.items == [] and len(asked) == 2


def test_dropping_files_without_unconfirmed_saves_does_not_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.mkv", "b.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    window.items[0].state = "uncertain"

    def fail(*_args: object) -> QMessageBox.StandardButton:
        raise AssertionError("asked")

    monkeypatch.setattr(QMessageBox, "question", fail)
    window.table.selectRow([i.path.name for i in window.items].index("b.mkv"))
    window.remove_selected()  # Only the unconfirmed row would need a question.
    assert [i.path.name for i in window.items] == ["a.mkv"]
    window.items[0].state = "queued"
    window.clear()
    assert window.items == []


@pytest.mark.parametrize("cancel", [False, True])
def test_the_origin_is_cleared_after_its_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    window.origin_value.setText("example.org")
    window.origin_label.setText("Forum")
    sent: list[str] = []

    def collect_batch(_client: object, job: CollectJob, *_args: object) -> None:
        sent.extend(o.origin.value for o in job.origins)
        if cancel:
            window.cancel_event.set()

    monkeypatch.setattr(main_window, "collect_batch", collect_batch)
    monkeypatch.setattr(window, "client", ClosingClient)
    window.collect()
    wait_until(lambda: not window.running)
    assert sent == ["example.org"]
    if cancel:  # The files left queued still belong to this origin.
        assert window.origin_value.text() == "example.org"
        assert window.origin_label.text() == "Forum"
    else:
        assert window.origin_value.text() == "" and window.origin_label.text() == ""
        assert window.status.text() == (
            "Queued: 1. Origin example.org was attached to this batch and is now cleared; "
            "recent origins are suggested as you type."
        )
        assert window.recent_origins.stringList() == ["example.org"]


@pytest.mark.parametrize("origin", [False, True])
def test_files_the_cache_spared_reading_are_counted_after_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: bool
) -> None:
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    if origin:
        window.origin_value.setText("example.org")

    def collect_batch(_client: object, job: CollectJob, emit: Any, *_args: object) -> None:
        for index, path in enumerate(job.paths):
            emit(Collected(index, CollectedFile(path, needs_read=index > 0)))

    monkeypatch.setattr(main_window, "collect_batch", collect_batch)
    monkeypatch.setattr(window, "client", ClosingClient)
    window.collect()
    wait_until(lambda: not window.running)
    note = (
        "2 files were not read again, so their detected issues are incomplete; right-click "
        "them and choose Read again to complete them."
    )
    if origin:
        assert window.status.text().endswith("suggested as you type. " + note)
    else:
        assert window.status.text() == "Queued: 3. " + note


def test_checking_before_collecting_shows_a_running_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    more, finish = threading.Event(), threading.Event()

    def collect_batch(_client: object, _job: object, emit: Any, *_args: object) -> None:
        emit(FileChecking(1, 3))
        more.wait(10)
        emit(FileChecking(2, 3))
        emit(BatchProgress(1, 2, 0))  # Moves the bar, to show that the count above arrived.
        finish.wait(10)

    monkeypatch.setattr(main_window, "collect_batch", collect_batch)
    monkeypatch.setattr(window, "client", ClosingClient)
    try:
        window.collect()
        assert window.status.text() == "Checking 3 files…"
        wait_until(lambda: window.status.text() == "Checking 2 of 3…")
        window.cancel()
        more.set()
        wait_until(lambda: window.progress.value() == 500)
        assert window.status.text() == "Cancelling…"
    finally:
        more.set()
        finish.set()
    wait_until(lambda: not window.running)


def test_read_again_collects_only_the_files_it_can_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.mkv", "b.mkv", "c.mkv", "d.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    spared, pending, complete, queued = window.items
    spared.state, spared.needs_read = "saved", True
    # A save waiting for review would be lost with its row: it stays.
    pending.state, pending.needs_read = "review", True
    complete.state = "saved"
    window.refresh_table()
    jobs: list[CollectJob] = []

    def collect_batch(_client: object, job: CollectJob, *_args: object) -> None:
        jobs.append(job)

    monkeypatch.setattr(main_window, "collect_batch", collect_batch)
    monkeypatch.setattr(window, "client", ClosingClient)
    window.table.selectAll()
    window.read_again_selected()
    wait_until(lambda: not window.running)
    # Only the spared file, read even though the cache knows it; the queued file waits for
    # Collect.
    assert len(jobs) == 1
    assert jobs[0].paths == [spared.path] and jobs[0].must_read(0)
    fresh = window.items[0]
    assert fresh is not spared and fresh.path == spared.path
    assert fresh.state == "queued" and fresh.read_again
    assert window.items[1:] == [pending, complete, queued]


def conflict(key: str, current: object, incoming: object, choices: list[str]) -> Conflict:
    return Conflict.model_validate(
        {"key": key, "current": current, "incoming": incoming, "choices": choices}
    )


def test_review_dialog_shows_readable_values_and_needs_every_choice() -> None:
    video = {"video_codec": "h264", "width": 1920, "height": 1080, "scan_type": "progressive"}
    conflicts = [
        conflict("/technical/duration_us", 734_000_000, 734_000_120, ["current", "incoming"]),
        conflict("/technical/primary_video", video, {**video, "video_codec": "hevc"}, ["current"]),
        conflict("/origin_details/0/label", None, "Forum", ["current", "incoming", "value"]),
    ]
    dialog = ReviewDialog(None, "a.mkv", conflicts)
    ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    found = dialog.findChild(QTableWidget)
    assert found is not None
    table: QTableWidget = found

    def row(index: int) -> list[str]:
        return [cell.text() if (cell := table.item(index, c)) else "" for c in range(3)]

    # Equal at millisecond precision, so the exact microseconds are shown too.
    assert row(0) == ["Duration", "12:14.000 (734,000,000 µs)", "12:14.000 (734,000,120 µs)"]
    assert row(1) == [
        "Video stream (codec differ)",
        "h264 · 1920x1080 · progressive",
        "hevc · 1920x1080 · progressive",
    ]
    assert row(2) == ["Origin label", "(none)", "Forum"]
    # Only the choices the server offers, and none preselected.
    assert [dialog.choices[1].itemData(i) for i in range(dialog.choices[1].count())] == [
        None,
        "current",
    ]
    assert not ok.isEnabled()
    dialog.use_all_collected()
    assert not ok.isEnabled()  # The video stream cannot take the collected value.
    dialog.choices[1].setCurrentIndex(1)
    assert ok.isEnabled()
    assert [(r.key, r.choice) for r in dialog.resolutions()] == [
        ("/technical/duration_us", "incoming"),
        ("/technical/primary_video", "current"),
        ("/origin_details/0/label", "incoming"),
    ]


def test_review_values_are_formatted_by_field() -> None:
    assert field_label("/unknown/thing") == "/unknown/thing"
    assert format_value("/technical/duration_us", 3_723_456_000) == "1:02:03.456"
    assert format_value("/technical/bitrate_bps", 4_520_000) == "4.52 Mb/s"
    assert format_value("/technical/container", None) == "unknown"
    assert format_value("/technical/primary_video", {"width": None}) == (
        "unknown codec · unknown size · unknown scan type"
    )
    assert format_value("/x", [1, 2]) == "[1, 2]"


def summary(file_id: int, video_id: int | None, assessment: str) -> FileSummary:
    return FileSummary.model_validate(
        {
            "id": file_id,
            "revision": 1,
            "video_id": video_id,
            "fingerprint": {"hash_algorithm": "blake3", "full_hash": "a" * 64, "byte_size": 1},
            "is_provisional": False,
            "assessment": assessment,
            "derivation_type": None,
            "technical": UNKNOWN_TECHNICAL.model_dump(mode="json"),
            "flaws": None,
            "probe_checks": None,
            "read_checks": None,
            "detections_complete": None,
            "detections": [],
        },
        strict=False,
    )


def identification(exact: FileSummary | None = None, tag: str = "absent") -> IdentificationResult:
    return IdentificationResult.model_validate(
        {
            "exact_match": None if exact is None else exact.model_dump(mode="json"),
            "identity_hint": {"status": tag, "candidate_file_ids": []},
            "warnings": [],
        },
        strict=False,
    )


def test_video_and_assessment_name_the_match_and_explain_tags(tmp_path: Path) -> None:
    item = CollectedFile(tmp_path / "a.mkv")
    assert video_cell(item) == ("", "")  # Not asked yet.
    assert known_assessment(item) is None
    item.identification = identification(tag="conflicting")
    text, tip = video_cell(item)
    assert text == "not in the catalog · Videx tag out of date"
    assert "Renaming replaces it" in tip
    assert known_assessment(item) is None
    # Asked before the save: a file the save added is new, unassigned and unreviewed.
    item.result = CollectionResult.model_validate(
        {"file_id": 22, "created": True, "revision": 1}, strict=False
    )
    text, tip = video_cell(item)
    assert text == "unidentified · Videx tag out of date"
    assert known_assessment(item) == "unreviewed"
    assert "#22" in tip and "Open in catalog to see possible matches" in tip
    item.result = CollectionResult.model_validate(
        {"file_id": 22, "created": False, "revision": 1}, strict=False
    )
    assert video_cell(item)[0] == "in the catalog · Videx tag out of date"
    assert known_assessment(item) is None
    item.identification = identification(summary(22, None, "rejected"))
    assert video_cell(item)[0] == "unidentified"
    assert known_assessment(item) == "rejected"


def column_texts(window: MainWindow, column: int) -> list[str]:
    cells = [window.table.item(row, column) for row in range(window.table.rowCount())]
    return [cell.text() for cell in cells if cell is not None]


def test_video_and_assessment_columns_sort(tmp_path: Path) -> None:
    answers = {
        "a.mkv": summary(1, 1073, "unreviewed"),
        "b.mkv": summary(2, 11, "kept"),
        "c.mkv": None,
        "d.mkv": summary(3, 107, "rejected"),
        "e.mkv": summary(4, None, "unreviewed"),
        "f.mkv": summary(5, 9, "kept"),
        "g.mkv": summary(6, 107, "needs_upgrade"),
        "i.mkv": summary(7, 12, "superseded"),
    }
    names = [*answers, "h.mkv"]  # h is not asked yet.
    for name in names:
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path / name for name in names])
    for item in window.items:
        if item.path.name in answers:
            item.identification = identification(answers[item.path.name])
    window.refresh_table()
    window.table.sortByColumn(3, Qt.SortOrder.AscendingOrder)
    assert column_texts(window, 3) == [
        "v9",
        "v11",
        "v12",
        "v107",
        "v107",
        "v1073",
        "not in the catalog",
        "unidentified",
        "",
    ]
    window.table.sortByColumn(4, Qt.SortOrder.AscendingOrder)
    assert list(zip(column_texts(window, 4), column_texts(window, 3), strict=True)) == [
        ("kept", "v9"),
        ("kept", "v11"),
        ("needs upgrade", "v107"),
        ("unreviewed", "v1073"),
        ("unreviewed", "unidentified"),
        ("superseded", "v12"),
        ("rejected", "v107"),
        ("", "not in the catalog"),
        ("", ""),
    ]


def test_catalog_column_shows_an_exact_match_before_it_is_saved(tmp_path: Path) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    [item] = window.items
    item.identification = identification(summary(22, 3, "kept"))
    item.state = "review"
    window.refresh_table()
    cell = window.table.item(0, 2)
    assert cell is not None and cell.text() == "#22" and cell.font().italic()
    assert "not saved yet" in cell.toolTip()
    item.result = CollectionResult.model_validate(
        {"file_id": 22, "created": False, "revision": 1}, strict=False
    )
    item.state = "saved"
    window.refresh_table()
    cell = window.table.item(0, 2)
    assert cell is not None and cell.text() == "#22" and not cell.font().italic()


def test_adding_says_what_was_added_and_left_out(tmp_path: Path) -> None:
    folder = tmp_path / "Show"
    (folder / "Season 1").mkdir(parents=True)
    (folder / "notes.txt").write_bytes(b"1")
    (tmp_path / "a.mkv").write_bytes(b"1")
    window = make_window(tmp_path)
    assert not window.placeholder.isHidden()
    add_files(window, [tmp_path / "a.mkv", folder])
    assert window.placeholder.isHidden()
    text = window.status.text()
    assert text.startswith("Added 1 file; 1 file in the list.")
    assert "Left out 1 non-video file." in text
    assert "Show has no videos directly inside; tick Include subfolders" in text
    add_files(window, [tmp_path / "a.mkv"])
    assert window.status.text() == "Added 0 files; 1 file in the list. 1 already listed."
    window.clear()
    assert not window.placeholder.isHidden()


def test_files_dropped_while_work_runs_are_added_for_the_next_collect(tmp_path: Path) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    window = make_window(tmp_path)
    window._busy(True)  # pyrefly: ignore[protected-access]
    assert window.add_files_button.isEnabled() and not window.clear_button.isEnabled()
    add_files(window, [tmp_path / "a.mkv"])
    assert [i.state for i in window.items] == ["queued"]
    assert "next Collect" in window.status.text()


class HeldSelect:
    """Stands in for ``select``: looks for the files once ``release`` is set or it is cancelled."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.cancelled = 0

    def __call__(
        self, paths: list[Path], include_subfolders: bool, cancelled: Callable[[], bool]
    ) -> Selection:
        while not self.release.wait(0.01):
            if cancelled():
                self.cancelled += 1
                break
        return select(paths, include_subfolders)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[HeldSelect]:
    held = HeldSelect()
    monkeypatch.setattr(main_window, "select", held)
    yield held
    held.release.set()


def test_collect_waits_until_the_files_are_listed_in_order(
    tmp_path: Path, held: HeldSelect
) -> None:
    for name in ("a.mkv", "b.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    window.add_paths([tmp_path / "b.mkv"])
    window.add_paths([tmp_path / "gone.mkv", tmp_path / "a.mkv"])
    assert window.status.text() == "Looking for files to add…" and window.items == []
    window._busy(True)  # pyrefly: ignore[protected-access]
    window._busy(False)  # pyrefly: ignore[protected-access] — other work ending meanwhile.
    assert not window.collect_button.isEnabled()
    held.release.set()
    wait_until(lambda: window.adding is None)
    assert [i.path.name for i in window.items] == ["b.mkv", "a.mkv"]
    assert window.collect_button.isEnabled()
    assert window.status.text() == (
        "Added 1 file; 2 files in the list. 1 selected item could not be found."
    )


@pytest.mark.parametrize("action", ["clear", "close"])
def test_clearing_or_closing_drops_files_still_being_added(
    tmp_path: Path, held: HeldSelect, action: str
) -> None:
    (tmp_path / "a.mkv").write_bytes(b"1")
    window = make_window(tmp_path)
    window.add_paths([tmp_path])
    window.add_paths([tmp_path / "a.mkv"])
    _ = window.clear() if action == "clear" else window.close()
    assert window.adding is None and window.collect_button.isEnabled()
    wait_until(lambda: held.cancelled == 1 and not tasks._running)
    assert window.items == []
    if action == "clear":
        assert window.status.text() == "The list is empty."
        held.release.set()
        add_files(window, [tmp_path])
        assert len(window.items) == 1


def test_files_that_cannot_be_added_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(*_args: object) -> Selection:
        raise PermissionError("denied")

    monkeypatch.setattr(main_window, "select", denied)
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    assert window.status.text() == "Could not add the files: PermissionError: denied"
    assert window.collect_button.isEnabled()


def test_a_selection_stays_on_its_files_when_more_are_added(tmp_path: Path) -> None:
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path / "c.mkv", tmp_path / "b.mkv"])
    window.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
    window.table.selectRow(1)
    assert [i.path.name for i in window.selected_items()] == ["c.mkv"]
    add_files(window, [tmp_path / "a.mkv"])
    assert [i.path.name for i in window.selected_items()] == ["c.mkv"]
    cells = [window.table.item(row, 0) for row in range(3)]
    assert [c.text() for c in cells if c is not None] == ["a.mkv", "b.mkv", "c.mkv"]


def test_a_selection_stays_on_its_files_when_a_refresh_sorts_them_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = {"a.mkv": "rejected", "b.mkv": "unreviewed", "c.mkv": "kept", "d.mkv": "kept"}
    after = {**before, "b.mkv": "kept", "c.mkv": "superseded"}
    for name in before:
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    for n, item in enumerate(window.items, 1):
        item.hashed = HashResult(fingerprint, LocalSnapshot.of(item.path))
        item.identification = identification(summary(n, n, before[item.path.name]))
    window.refresh_table()
    window.table.sortByColumn(4, Qt.SortOrder.AscendingOrder)
    window.table.selectRow(0)
    assert [i.path.name for i in window.selected_items()] == ["c.mkv"]

    def refresh(_client: object, targets: list[batch.RefreshTarget], *_: object) -> batch.Refreshed:
        answers = [
            (t.item, identification(summary(n, n, after[t.filename])))
            for n, t in enumerate(targets, 1)
        ]
        return batch.Refreshed(answers, [])

    monkeypatch.setattr(main_window, "refresh", refresh)
    monkeypatch.setattr(window, "client", ClosingClient)
    window.refresh_status()
    wait_until(lambda: not window.running)
    assert column_texts(window, 0) == ["b.mkv", "d.mkv", "c.mkv", "a.mkv"]
    assert [i.path.name for i in window.selected_items()] == ["c.mkv"]


def select_files(window: MainWindow, *names: str) -> None:
    window.table.clearSelection()
    window.select_items([i for i in window.items if i.path.name in names])
    assert sorted(i.path.name for i in window.selected_items()) == sorted(names)


@pytest.mark.parametrize("order", [Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder, None])
def test_only_files_still_listed_stay_selected_when_others_leave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: Qt.SortOrder | None
) -> None:
    def yes(*_args: object) -> QMessageBox.StandardButton:
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", yes)
    for name in ("a.mkv", "b.mkv", "c.mkv", "d.mkv", "e.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    add_files(window, [tmp_path])
    if order is not None:
        window.table.sortByColumn(0, order)
    select_files(window, "a.mkv", "c.mkv")
    gone = tmp_path / "a.mkv"
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    window.trash = lambda _path: True
    window.confirm_trash(
        RejectedCheck(
            rejected=[SavedFile(gone, 1, HashResult(fingerprint, LocalSnapshot.of(gone)))]
        )
    )
    wait_until(lambda: not window.running)
    assert sorted(column_texts(window, 0)) == ["b.mkv", "c.mkv", "d.mkv", "e.mkv"]
    assert [i.path.name for i in window.selected_items()] == ["c.mkv"]
    window.remove_selected()
    assert sorted(column_texts(window, 0)) == ["b.mkv", "d.mkv", "e.mkv"]
    assert window.selected_items() == []


def test_esc_unselects_all_rows_except_while_typing(tmp_path: Path) -> None:
    for name in ("a.mkv", "b.mkv"):
        (tmp_path / name).write_bytes(b"1")
    window = make_window(tmp_path)
    window.show()
    window.activateWindow()
    add_files(window, [tmp_path])
    for widget, left in ((window.origin_value, 2), (window.refresh_button, 0), (window.table, 0)):
        window.table.selectAll()
        widget.setFocus()
        QTest.keyClick(widget, Qt.Key.Key_Escape)
        assert len(window.selected_items()) == left


def test_files_are_not_checked_on_the_ui_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a slow disk, each check would freeze the window for as long as it takes."""
    folder = tmp_path / "videos"
    folder.mkdir()
    names = ("a.mkv", "b.mkv")
    for name in names:
        (folder / name).write_bytes(b"1")
    fingerprint = Fingerprint(hash_algorithm="blake3", full_hash="a" * 64, byte_size=1)
    snapshots = {name: LocalSnapshot.of(folder / name) for name in names}
    window = make_window(tmp_path)
    checks: list[tuple[str, bool]] = []  # What was called, and whether on the UI thread.

    def watch(method: str) -> None:
        original = getattr(Path, method)

        def watched(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path.is_relative_to(folder):
                checks.append((method, threading.current_thread() is threading.main_thread()))
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, method, watched)

    for method in ("stat", "is_file", "is_dir", "exists", "resolve", "iterdir"):
        watch(method)

    def checked() -> set[str]:
        assert not [method for method, on_ui_thread in checks if on_ui_thread]
        found = {method for method, _ in checks}
        checks.clear()
        return found

    add_files(window, [folder, folder / "a.mkv"])
    assert checked() >= {"is_dir", "is_file", "resolve", "iterdir"}

    monkeypatch.setattr(window, "client", ClosingClient)
    monkeypatch.setattr(ClosingClient, "batch_limit", MAX_BATCH_ITEMS, raising=False)

    def prepare(path: Path, *_args: object) -> CollectedFile:
        item = CollectedFile(path, hashed=HashResult(fingerprint, snapshots[path.name]))
        item.result = CollectionResult.model_validate(
            {"file_id": 7, "created": True, "revision": 1}, strict=False
        )
        item.move_to("failed", "")  # Final, so nothing is sent.
        return item

    monkeypatch.setattr(batch, "prepare", prepare)
    window.collect()
    wait_until(lambda: not window.running)
    assert checked() == {"stat"}

    used: list[list[Path]] = []

    def use(_purpose: object, paths: list[Path], _notes: object) -> None:
        used.append(paths)

    monkeypatch.setattr(window.copies, "_use_paths", use)
    window.open_link(play_link(7))
    wait_until(lambda: used)
    assert used == [[folder / "a.mkv"]] and checked() == {"stat"}

    for item in window.items:
        item.state = "saved"
    asked_after: list[set[str]] = []

    def yes(*_args: object) -> QMessageBox.StandardButton:
        asked_after.append(checked())
        return QMessageBox.StandardButton.Yes

    def trash(_path: Path) -> bool:
        return True

    monkeypatch.setattr(QMessageBox, "question", yes)
    monkeypatch.setattr(window, "trash", trash)
    window.trash_duplicates()
    wait_until(lambda: not window.running)
    assert asked_after == [set()]  # Duplicates are found from what hashing recorded.
    assert checked() == {"stat"}  # Checked again just before moving.
    assert [i.path.name for i in window.items] == ["a.mkv"]


def test_review_dialog_is_freed_when_unreferenced() -> None:
    # A dialog kept alive by its own signal connections is deleted only after the
    # QApplication at interpreter exit, which crashes the process on Windows.
    dialog = ReviewDialog(None, "a.mkv", [conflict("/technical/container", "a", "b", ["current"])])
    ref = weakref.ref(dialog)
    del dialog
    _ = gc.collect()
    assert ref() is None
