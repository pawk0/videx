"""Drive the real collector window offscreen, one command per line on stdin.

    uv run --offline python -u .claude/skills/run-videx/collector.py WORKDIR [SERVER_URL]

WORKDIR holds the API key (``key``, as serve.sh writes it), the collector's settings and hash
cache, and ``shots/``. After each command the driver prints ``ready>``. Commands:

    add PATH...           add files or folders to the list
    clear                 clear the list
    reread on|off         tick or untick "Re-read known files"
    outdated on|off       tick or untick "Read files with outdated checks" (on by default)
    origin VALUE          type a batch origin (empty VALUE clears it)
    collect               click Collect and wait for the batch to finish
    select all|none|ROWS  select table rows (0-based, comma-separated)
    menu                  list the right-click menu for the selection, with enabled state
    menu TEXT             click that menu item and wait for any work it starts
    click TEXT            click the window button labelled TEXT and wait for its work
    rows                  print each row: file, state, notes
    status                print the status line
    shot NAME             save WORKDIR/shots/NAME.png
    sql cache|catalog SQL run SQL on the hash cache or the server's database
    quit                  close the window and exit
"""

import os
import shlex
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from keyring.backends.fail import Keyring
from PySide6.QtCore import QItemSelectionModel, QPoint, QSettings
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QPushButton

from videx_collector.cache import HashCache
from videx_collector.credentials import KeyStore
from videx_collector.ui import dialogs, local_copies, main_window
from videx_collector.ui.main_window import MainWindow
from videx_collector.ui.tasks import collect_garbage_on_ui_thread
from videx_collector.ui.text import notes_line

work = Path(sys.argv[1]).resolve()
server = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8765"
shots = work / "shots"
shots.mkdir(parents=True, exist_ok=True)


# ------------------------------------------------------------ headless stand-ins

menu_seen: list[tuple[str, bool]] = []
menu_choice: str | None = None


class ScriptedMenu(QMenu):
    """The window builds and wires its menu as usual; "showing" it records the items and
    clicks the one asked for. (Patching QMenu.exec on the class has no effect.)"""

    def exec(self, *_args: object) -> None:
        menu_seen.clear()
        menu_seen.extend((a.text(), a.isEnabled()) for a in self.actions() if a.text())
        for action in self.actions():
            if menu_choice is not None and action.text() == menu_choice and action.isEnabled():
                action.trigger()


class AnsweringBox(QMessageBox):
    """Message boxes are modal and would wait forever offscreen: print them, answer Yes/OK."""

    @staticmethod
    def question(_parent: object, _title: str, text: str, *_a: object, **_k: object):
        print(f"[question, answered Yes] {text}")
        return QMessageBox.StandardButton.Yes

    @staticmethod
    def information(_parent: object, _title: str, text: str, *_a: object, **_k: object):
        print(f"[information] {text}")
        return QMessageBox.StandardButton.Ok

    @staticmethod
    def warning(_parent: object, _title: str, text: str, *_a: object, **_k: object):
        print(f"[warning] {text}")
        return QMessageBox.StandardButton.Ok


main_window.QMenu = ScriptedMenu
main_window.QMessageBox = AnsweringBox
local_copies.QMessageBox = AnsweringBox
dialogs.QMessageBox = AnsweringBox

# ------------------------------------------------------------ the window

app = QApplication([])
collect_garbage_on_ui_thread(app)
settings = QSettings(str(work / "collector.ini"), QSettings.Format.IniFormat)
settings.setValue("server_url", server)
keys = KeyStore(backend=Keyring())  # No credential store here: the key lasts this session.
keys.save((work / "key").read_text().strip())
window = MainWindow(keys, settings, cache=HashCache(work / "hash-cache.sqlite3"))
window.resize(1500, 500)
window.show()


def pump(condition: Callable[[], object], seconds: float = 300) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError(f"still waiting after {seconds} s")
        app.processEvents()
        time.sleep(0.02)
    for _ in range(20):
        app.processEvents()


def started_and_settled() -> None:
    """Let work the last action started begin, then wait for it to end."""
    try:
        pump(lambda: window.running, 2)
    except TimeoutError:
        pump(lambda: True)  # Nothing started (or it ended already).
        return
    pump(lambda: not window.running)


def select(spec: str) -> None:
    window.table.clearSelection()
    if spec == "all":
        window.table.selectAll()
    elif spec != "none":
        model = window.table.selectionModel()
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        for row in spec.split(","):  # selectRow() would replace the selection each time.
            model.select(window.table.model().index(int(row), 0), flags)
    print(f"selected {len(window.selected_items())}")


def add(rest: str) -> None:
    window.add_paths([Path(p) for p in shlex.split(rest)])
    pump(lambda: window.adding is None)
    print(window.status.text())


def clear(_rest: str) -> None:
    window.clear_button.click()
    pump(lambda: True)


def collect(_rest: str) -> None:
    window.collect_button.click()
    started_and_settled()
    print(window.status.text())


def menu(rest: str) -> None:
    global menu_choice
    menu_choice = rest or None
    window.table.customContextMenuRequested.emit(QPoint(10, 10))
    if menu_choice is None:
        for text, enabled in menu_seen:
            print(f"  {text}{'' if enabled else '  (disabled)'}")
        return
    if (menu_choice, True) not in menu_seen:
        print(f"not clickable: {menu_choice!r} in {menu_seen}")
    menu_choice = None
    started_and_settled()
    print(window.status.text())


def click(rest: str) -> None:
    buttons = [b for b in window.findChildren(QPushButton) if b.text() == rest]
    if not buttons:
        print(f"no button {rest!r}")
        return
    buttons[0].click()
    started_and_settled()
    print(window.status.text())


def rows(_rest: str) -> None:
    for index, item in enumerate(window.items):
        print(f"{index}: {item.path.name} [{item.state}]")
        notes = notes_line([item.message, *item.warnings])
        if notes:
            print(f"     {notes}")


def shot(rest: str) -> None:
    window.fit_columns()
    pump(lambda: True)
    path = shots / f"{rest or 'window'}.png"
    window.grab().save(str(path))
    print(path)


def sql(rest: str) -> None:
    target, _, statement = rest.partition(" ")
    database = work / ("hash-cache.sqlite3" if target == "cache" else "videx.sqlite3")
    if target == "cache" and window.cache is not None:
        # A lookup of an existing file opens the cache, which first creates or upgrades it.
        _ = window.cache.lookup(Path(__file__))
    with closing(sqlite3.connect(database)) as conn, conn:
        for row in conn.execute(statement).fetchall():
            print(row)


COMMANDS: dict[str, Callable[[str], None]] = {
    "add": add,
    "clear": clear,
    "reread": lambda rest: window.reread.setChecked(rest == "on"),
    "outdated": lambda rest: window.read_outdated.setChecked(rest == "on"),
    "origin": window.origin_value.setText,
    "collect": collect,
    "select": select,
    "menu": menu,
    "click": click,
    "rows": rows,
    "status": lambda _rest: print(window.status.text()),
    "shot": shot,
    "sql": sql,
}


def run(line: str) -> bool:
    """Run one command line; False after ``quit``."""
    command, _, rest = line.strip().partition(" ")
    if command == "quit":
        return False
    if command in COMMANDS:
        COMMANDS[command](rest.strip())
    elif command:
        print(f"unknown command {command!r}")
    return True


print("ready>", flush=True)
for line in sys.stdin:
    try:
        keep_going = run(line)
    except Exception as exc:  # noqa: BLE001  (a bad command must not end the session)
        print(f"error: {type(exc).__name__}: {exc}")
        keep_going = True
    print("ready>", flush=True)
    if not keep_going:
        break
window.close()
