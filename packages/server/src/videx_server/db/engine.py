"""Engine setup and explicit SQLite transactions (docs/SCHEMA.md section 6).

The driver's implicit transaction handling is disabled so SQLAlchemy's ``begin`` event can
issue the statement itself: ``BEGIN IMMEDIATE`` for state-dependent writes (taken before any
read), plain ``BEGIN`` for reads.
"""

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import ConnectionPoolEntry

from videx_server.errors import server_busy

BUSY_TIMEOUT_SECONDS = 5.0


def _make_engine(path: Path, begin_statement: str) -> Engine:
    engine = create_engine(
        f"sqlite+pysqlite:///{path.as_posix()}",
        connect_args={"timeout": BUSY_TIMEOUT_SECONDS, "check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection: sqlite3.Connection, _: ConnectionPoolEntry) -> None:
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA synchronous = FULL")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(connection: Connection) -> None:
        connection.exec_driver_sql(begin_statement)

    return engine


def _is_busy(exc: OperationalError) -> bool:
    message = str(exc.orig).lower()
    return "locked" in message or "busy" in message


class Database:
    """Read and write sessions over one SQLite file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.read_engine = _make_engine(path, "BEGIN")
        self.write_engine = _make_engine(path, "BEGIN IMMEDIATE")
        self._read = sessionmaker(self.read_engine, expire_on_commit=False, autoflush=True)
        self._write = sessionmaker(self.write_engine, expire_on_commit=False, autoflush=True)

    @contextmanager
    def read(self) -> Generator[Session]:
        try:
            with self._read() as session, session.begin():
                yield session
        except OperationalError as exc:
            if _is_busy(exc):
                raise server_busy() from exc
            raise

    @contextmanager
    def write(self) -> Generator[Session]:
        """One short ``BEGIN IMMEDIATE`` transaction; commits on success, else rolls back."""
        try:
            with self._write() as session, session.begin():
                yield session
        except OperationalError as exc:
            if _is_busy(exc):
                raise server_busy() from exc
            raise

    def dispose(self) -> None:
        self.read_engine.dispose()
        self.write_engine.dispose()
