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
    _ = socket.write(link.encode()[:MAX_LINK_LENGTH] + b"\n")
    sent = socket.waitForBytesWritten(TIMEOUT_MS)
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
            buffer = bytearray()

            def read(socket: QLocalSocket = socket, buffer: bytearray = buffer) -> None:
                buffer.extend(socket.readAll().data())
                if b"\n" in buffer or len(buffer) > MAX_LINK_LENGTH:
                    line = bytes(buffer).split(b"\n", 1)[0][:MAX_LINK_LENGTH]
                    buffer.clear()
                    socket.disconnectFromServer()
                    text = line.decode(errors="replace")
                    # Outside the socket's signal, since handling may open dialogs.
                    QTimer.singleShot(0, self, lambda: self.handler(text))

            socket.readyRead.connect(read)
            socket.disconnected.connect(socket.deleteLater)
            if socket.bytesAvailable():
                read()


def probe(name: str) -> bool:
    """True when a collector is listening under ``name``."""
    socket = QLocalSocket()
    socket.connectToServer(name)
    if not socket.waitForConnected(TIMEOUT_MS // 4):
        return False
    socket.abort()
    return True
