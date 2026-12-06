"""Hand a catalog link to the collector that is already running, so one window handles it.

Only the link text travels, over a local socket that only this user can open; the receiving
collector parses it as strictly as a link from the browser.
"""

import getpass
import re
from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from videx_collector.links import MAX_LINK_LENGTH

TIMEOUT_MS = 2000


def server_name() -> str:
    try:
        user = getpass.getuser()
    except OSError, KeyError:
        user = "user"
    return "videx-collector-" + (re.sub(r"[^A-Za-z0-9_.-]", "_", user) or "user")


def forward(link: str, name: str | None = None) -> bool:
    """Send ``link`` to a running collector; False when none answered."""
    socket = QLocalSocket()
    socket.connectToServer(name or server_name())
    if not socket.waitForConnected(TIMEOUT_MS):
        return False
    data = link.encode()[:MAX_LINK_LENGTH] + b"\n"
    # Once a collector has answered, the link is its to handle: report it sent, whatever the
    # waits below say. The running collector closes the connection as soon as it has read the
    # link, and on Windows the write completes in the background, so waiting for it can report
    # failure for a link that arrived; this collector would then handle it a second time, in a
    # window of its own.
    sent = socket.write(data) == len(data)
    _ = socket.flush()
    # The waits only keep this process alive until the bytes are out.
    if socket.bytesToWrite() > 0:
        _ = socket.waitForBytesWritten(TIMEOUT_MS)
    socket.disconnectFromServer()
    if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
        _ = socket.waitForDisconnected(TIMEOUT_MS)
    return sent


class LinkServer(QObject):
    """Receives links from collectors started later and passes each to ``handler``."""

    def __init__(
        self, handler: Callable[[str], None], parent: QObject | None = None, name: str = ""
    ) -> None:
        super().__init__(parent)
        self.handler = handler
        self.name = name or server_name()
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._accept)
        self.pending: dict[QLocalSocket, bytearray] = {}

    def listen(self) -> bool:
        """Start receiving links, unless another collector already does."""
        # Asking first matters: on Windows several servers can share a pipe name, and on Linux
        # and macOS listening can replace another server's socket file.
        if probe(self.name):
            return False
        # A collector that crashed can leave its socket file behind on Linux and macOS.
        _ = QLocalServer.removeServer(self.name)
        return self.server.listen(self.name)

    def _accept(self) -> None:
        while (socket := self.server.nextPendingConnection()) is not None:
            # Python keeps each connection until it is done, instead of a closure holding the
            # socket: a connection that closes without sending (another collector checking
            # whether this one runs) would otherwise leave a callback on a deleted socket.
            self.pending[socket] = bytearray()
            socket.readyRead.connect(self._read)
            socket.disconnected.connect(self._closed)
            self._read(socket)
            if socket.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                self._drop(socket)

    def _read(self, socket: QLocalSocket | None = None) -> None:
        socket = socket or self._sender_socket()
        if socket is None or (buffer := self.pending.get(socket)) is None:
            return
        buffer.extend(socket.readAll().data())
        if b"\n" not in buffer and len(buffer) <= MAX_LINK_LENGTH:
            return
        text = bytes(buffer).split(b"\n", 1)[0][:MAX_LINK_LENGTH].decode(errors="replace")
        self._drop(socket)
        # Outside the socket's signal, since handling may open dialogs.
        QTimer.singleShot(0, self, lambda: self.handler(text))

    def _closed(self) -> None:
        if (socket := self._sender_socket()) is not None:
            self._drop(socket)

    def _sender_socket(self) -> QLocalSocket | None:
        sender = self.sender()
        return sender if isinstance(sender, QLocalSocket) else None

    def _drop(self, socket: QLocalSocket) -> None:
        if self.pending.pop(socket, None) is None:
            return
        socket.readyRead.disconnect(self._read)
        socket.disconnected.disconnect(self._closed)
        socket.abort()
        socket.deleteLater()


def probe(name: str) -> bool:
    """True when a collector is listening under ``name``."""
    socket = QLocalSocket()
    socket.connectToServer(name)
    if not socket.waitForConnected(TIMEOUT_MS // 4):
        return False
    socket.abort()
    return True
