"""Shared fixtures: a server on a fresh catalog, reached as the collector and as a browser."""

import os
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from videx.server.app import Settings, create_app
from videx.server.context import Videx
from videx.server.db import Sessions

KEY = "k" * 40
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # The collector's window, unseen.


def item(n: int, name: str = "", **technical: object) -> dict[str, object]:
    """A collect item for a file whose hash ends in ``n``."""
    full_hash = f"{n:064x}"
    return {
        "fingerprint": {"full_hash": full_hash, "byte_size": 1000 + n},
        "filename": name or f"file {n}.mkv",
        "technical": technical,
    }


def dispose(sessions: Sessions) -> None:
    """Close the catalog's pooled connections, which would otherwise leak (a ResourceWarning)."""
    with sessions() as session:
        engine = session.get_bind()
    assert isinstance(engine, Engine)
    engine.dispose()


@pytest.fixture
def app(tmp_path: Path) -> Iterator[Videx]:
    created = create_app(Settings(api_key=KEY, database=tmp_path / "catalog.sqlite3"))
    yield created
    dispose(created.sessions)


@pytest.fixture
def api(app: Videx) -> TestClient:
    return TestClient(app, headers={"Authorization": f"Bearer {KEY}"})


@pytest.fixture
def web(app: Videx) -> TestClient:
    browser = TestClient(app, follow_redirects=False)
    assert browser.post("/sign-in", data={"api_key": KEY}).status_code == 303
    return browser


@pytest.fixture
def session(app: Videx) -> Iterator[Session]:
    with app.sessions.begin() as open_session:
        yield open_session


@pytest.fixture
def server(app: Videx) -> Iterator[str]:
    """The app listening on a local port, for the collector's real HTTP client."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    running = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    while not running.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{port}"
    running.should_exit = True
    thread.join()
