"""What the collector needs from this computer: the credential store, one running instance,
outside viewers, and threads for work that would block the window."""

import gc
import getpass
import re
import shlex
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import override

import keyring
import keyring.errors
from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from videx.collector.links import MAX_LENGTH

SERVICE, ACCOUNT = "videx-collector", "api-key"
DEFAULT_VIEWER = "video-compare"
DEFAULT_ARGUMENTS = "{left} {right}"
_PLACEHOLDER = re.compile(r"\{(left|right)\}")


class KeyStore:
    """The API key, in the system credential store; for this session only when there is none."""

    def __init__(self) -> None:
        self.session: str | None = None

    def load(self) -> str:
        if self.session is not None:
            return self.session
        try:
            return keyring.get_password(SERVICE, ACCOUNT) or ""
        except keyring.errors.KeyringError:
            return ""

    def save(self, key: str) -> bool:
        """False when the key could only be kept until the collector closes."""
        self.session = key
        try:
            keyring.set_password(SERVICE, ACCOUNT, key)
        except keyring.errors.KeyringError:
            return False
        return True


def viewer_command(program: str, arguments: str, left: Path, right: Path) -> list[str]:
    """The viewer's command line, with ``{left}`` and ``{right}`` replaced; ValueError if bad.

    The program is started directly, never through a shell."""
    tokens = shlex.split(arguments.strip() or DEFAULT_ARGUMENTS)
    if {m[1] for t in tokens for m in _PLACEHOLDER.finditer(t)} != {"left", "right"}:
        raise ValueError("the viewer's arguments must contain both {left} and {right}")
    paths = {"left": str(left), "right": str(right)}
    # One pass per token, so a path that itself contains "{right}" is left alone.
    return [
        program.strip() or DEFAULT_VIEWER,
        *(_PLACEHOLDER.sub(lambda m: paths[m[1]], t) for t in tokens),
    ]


def launch(command: list[str]) -> subprocess.Popen[bytes]:
    """Start a program without waiting for it; OSError when it cannot be started."""
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


# ---------------------------------------------------------------- one instance


def _socket_name() -> str:
    return "videx-collector-" + re.sub(r"[^A-Za-z0-9_.-]", "_", getpass.getuser())


def forward(link: str) -> bool:
    """Hand ``link`` to the collector already running; False when none answers."""
    socket = QLocalSocket()
    socket.connectToServer(_socket_name())
    if not socket.waitForConnected(2000):
        return False
    data = link.encode()[:MAX_LENGTH] + b"\n"
    sent = socket.write(data) == len(data)
    socket.flush()
    if socket.bytesToWrite():
        socket.waitForBytesWritten(2000)  # Only keeps this process alive until the bytes leave.
    socket.disconnectFromServer()
    return sent


class LinkServer(QObject):
    """Receives links from collectors started later, so one window handles them all."""

    def __init__(self, handler: Callable[[str], None], parent: QObject) -> None:
        super().__init__(parent)
        self.handler = handler
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._accept)

    def listen(self) -> bool:
        probe = QLocalSocket()
        probe.connectToServer(_socket_name())
        if probe.waitForConnected(500):
            return False  # Another collector answers; replacing its socket would orphan it.
        QLocalServer.removeServer(_socket_name())  # A crashed collector's leftover socket.
        return self.server.listen(_socket_name())

    def _accept(self) -> None:
        while (socket := self.server.nextPendingConnection()) is not None:
            socket.waitForReadyRead(2000)
            text = bytes(socket.readAll().data()).split(b"\n", 1)[0][:MAX_LENGTH]
            socket.abort()
            socket.deleteLater()
            if text:  # Handled after this signal, since handling may open dialogs.
                QTimer.singleShot(0, self, partial(self.handler, text.decode(errors="replace")))


# ---------------------------------------------------------------- background work


class _Signals(QObject):
    progress = Signal(object)
    done = Signal()


_running: set[QRunnable] = set()  # Tasks stay alive until their result has arrived.


class Task[T](QRunnable):
    """Runs ``work(progress)`` on the thread pool; the callbacks run on the window's thread."""

    def __init__(self, work: Callable[[Callable[[object], None]], T]) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self.work = work
        self.signals = _Signals()
        self.result: T | None = None
        self.error = ""

    @override
    def run(self) -> None:
        try:
            self.result = self.work(self.signals.progress.emit)
        except Exception as error:  # noqa: BLE001 — shown to the person rather than lost
            self.error = f"{type(error).__name__}: {error}"
        self.signals.done.emit()


def start[T](
    work: Callable[[Callable[[object], None]], T],
    done: Callable[[T | None, str], None],
    progress: Callable[[object], None] = lambda _: None,
) -> None:
    """Run ``work`` in the background; ``done(result, error)`` follows on the window's thread."""
    task = Task(work)
    _running.add(task)

    def finish() -> None:
        _running.discard(task)
        done(task.result, task.error)

    task.signals.progress.connect(progress)
    task.signals.done.connect(finish)
    QThreadPool.globalInstance().start(task)


def collect_garbage_on_ui_thread(parent: QObject) -> None:
    """Run Python's cycle collection only on the window's thread. Left automatic, it can run on
    a worker thread and destroy a Qt object there, which later crashes the window's thread."""
    gc.disable()
    timer = QTimer(parent)
    timer.timeout.connect(_collect_if_due)
    timer.start(500)


def _collect_if_due() -> None:
    """Collect the oldest generation that automatic collection would have collected by now."""
    counts, thresholds = gc.get_count(), gc.get_threshold()
    for generation in (2, 1, 0):
        if 0 < thresholds[generation] < counts[generation]:
            gc.collect(generation)
            return
