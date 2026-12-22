"""Whether the server in the settings can be reached: checked in the background, and shown."""

import time
from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import ValidationError
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QLabel

from videx_collector.client import ApiError, UncertainOutcome, VidexClient
from videx_collector.credentials import KeyStore
from videx_collector.ui import tasks
from videx_collector.ui.server import checks_mismatch, server_summary
from videx_collector.ui.settings import Settings
from videx_contracts.api.resources import ServerInfo

# How often the main window asks the server whether it is reachable, and how long it waits.
SERVER_CHECK_MS = 60_000
SERVER_CHECK_TIMEOUT = httpx.Timeout(5.0)

type ConnectionState = Literal["connected", "mismatched", "rejected", "failing", "unreachable"]
# The mark and words beside the server's address, by what the last check found.
CONNECTION_LABELS: dict[ConnectionState, tuple[str, str]] = {
    "connected": ("#2e9d44", "Connected"),
    "mismatched": ("#d08a00", "Connected, checks differ"),
    "rejected": ("#d08a00", "Reachable, API key rejected"),
    "failing": ("#d08a00", "Reachable, but answering with errors"),
    "unreachable": ("#d0453a", "Not reachable"),
}


@dataclass(frozen=True)
class Connection:
    """What one check of the server found; ``detail`` goes in the tooltip."""

    state: ConnectionState
    detail: str
    info: ServerInfo | None = None  # What the server said, when it answered.


def check_connection(client: VidexClient) -> Connection:
    """Ask for ``/server-info``: it needs the API key, so success also proves the key works."""
    try:
        info = client.server_info()
    except ApiError as exc:
        if exc.status == 401:
            return Connection("rejected", "The server does not accept the API key in Settings.")
        return Connection("failing", f"The server answered {exc.status}: {exc.message}")
    except UncertainOutcome as exc:
        return Connection("unreachable", str(exc))
    except ValidationError:
        return Connection("failing", "The server's answer was not what this collector expects.")
    state: ConnectionState = "connected" if checks_mismatch(info) is None else "mismatched"
    return Connection(state, server_summary(info), info)


class ServerStatus(QLabel):
    """Says beside the server's address whether it can be reached, and keeps that up to date
    between ``start`` and ``stop``."""

    def __init__(self, settings: Settings, keys: KeyStore) -> None:
        super().__init__()
        self.setTextFormat(Qt.TextFormat.RichText)
        self.settings = settings
        self.keys = keys
        # The settings the running check uses; None while none is running.
        self.checking: tuple[str, str] | None = None
        self.connection: Connection | None = None
        self.timer = QTimer(self)
        self.timer.setInterval(SERVER_CHECK_MS)
        self.timer.timeout.connect(self.check)

    @property
    def batch_limit(self) -> int | None:
        """The most items a batch may hold, when the server has said."""
        info = self.connection.info if self.connection is not None else None
        return info.max_batch_items if info is not None else None

    def start(self) -> None:
        self.check()
        self.timer.start()

    def stop(self) -> None:
        self.timer.stop()

    def check_new_settings(self) -> None:
        """Check again, showing "Checking" until the new settings have been tried."""
        self.connection = None
        self.check()

    def _wanted(self) -> tuple[str, str] | None:
        key = self.keys.load()
        return (self.settings.server_url, key) if self.settings.server_url and key else None

    def check(self) -> None:
        """Ask the server, in the background, whether it can be reached with these settings."""
        wanted = self._wanted()
        if wanted is None:
            self.connection = None
            self.setText("")
            self.setToolTip("")
            return
        if self.connection is None:
            self.setText("· Checking the server…")
            self.setToolTip("")
        if self.checking is not None:
            return  # The running check asks again if the settings changed meanwhile.
        try:
            client = VidexClient(*wanted, timeout=SERVER_CHECK_TIMEOUT)
        except ValueError as exc:
            self._show(Connection("unreachable", str(exc)))
            return
        self.checking = wanted

        def work(_: tasks.Report) -> Connection:
            with client:
                return check_connection(client)

        def finished(found: Connection) -> None:
            checked, self.checking = self.checking, None
            if checked != self._wanted():  # Settings changed meanwhile: ask again.
                self.connection = None
                self.check()
                return
            self._show(found)

        def failed(error: str) -> None:
            self.checking = None
            self._show(Connection("failing", error))

        _ = tasks.start(work, finished, failed)

    def _show(self, found: Connection) -> None:
        self.connection = found
        color, words = CONNECTION_LABELS[found.state]
        self.setText(f'· <span style="color:{color}">●</span> {words}')
        self.setToolTip(
            f"{found.detail}\nChecked at {time.strftime('%H:%M:%S')}; checked again every "
            f"{SERVER_CHECK_MS // 1000} s and after Settings are saved."
        )
