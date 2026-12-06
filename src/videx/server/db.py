"""Tables, the SQLite engine, and schema upgrades (docs/DESIGN.md "Data").

Every transaction starts with ``BEGIN IMMEDIATE``: one writer at a time, decided before any read,
so a check and the write that depends on it can never interleave with another request's.
"""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Literal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import Connection
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import ConnectionPoolEntry
from sqlalchemy.schema import CreateIndex, CreateTable

from videx.server import legacy
from videx.wire import Assessment, ScanType

SCHEMA_VERSION = 1
type Clip = Literal["unknown", "clip", "not_clip"]
type Derivation = Literal["reencode", "remux", "clip_extraction", "assembly", "other_unknown"]
CLIPS: tuple[Clip, ...] = ("unknown", "clip", "not_clip")
DERIVATIONS: tuple[Derivation, ...] = (
    "reencode",
    "remux",
    "clip_extraction",
    "assembly",
    "other_unknown",
)


class Base(DeclarativeBase):
    pass


class Video(Base):
    __tablename__ = "videos"
    __table_args__ = (
        CheckConstraint("clip_classification IN ('unknown', 'clip', 'not_clip')"),
        CheckConstraint("source_video_id IS NULL OR clip_classification = 'clip'"),
        {"sqlite_autoincrement": True},  # Video numbers are never reused.
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    clip_classification: Mapped[Clip] = mapped_column(Text, default="unknown")
    source_video_id: Mapped[int | None] = mapped_column(ForeignKey("videos.id"), index=True)


class Component(Base):
    """One entry in a combined video's ordered list of the videos it contains."""

    __tablename__ = "video_components"
    video_id: Mapped[int] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    component_video_id: Mapped[int] = mapped_column(ForeignKey("videos.id"), index=True)
    notes: Mapped[str | None] = mapped_column(Text)


class File(Base):
    __tablename__ = "files"
    __table_args__ = (
        CheckConstraint(
            "assessment IN ('unreviewed', 'kept', 'needs_upgrade', 'superseded', 'rejected')"
        ),
        CheckConstraint(
            "derivation_type IN ('reencode', 'remux', 'clip_extraction', 'assembly',"
            " 'other_unknown')"
        ),
        UniqueConstraint("full_hash", "byte_size"),
        Index("ix_files_video_id", "video_id"),
        {"sqlite_autoincrement": True},
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    video_id: Mapped[int | None] = mapped_column(ForeignKey("videos.id"))
    # Only records entered by hand before 0.14 lack a fingerprint; collected files have one.
    full_hash: Mapped[str | None] = mapped_column(Text)
    byte_size: Mapped[int | None] = mapped_column(BigInteger)
    assessment: Mapped[Assessment] = mapped_column(Text, default="unreviewed")
    derivation_type: Mapped[Derivation | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    flaws: Mapped[str | None] = mapped_column(Text)
    duration_us: Mapped[int | None] = mapped_column(BigInteger)
    container: Mapped[str | None] = mapped_column(Text)
    video_codec: Mapped[str | None] = mapped_column(Text)
    width: Mapped[int | None] = mapped_column(BigInteger)
    height: Mapped[int | None] = mapped_column(BigInteger)
    scan_type: Mapped[ScanType | None] = mapped_column(Text)
    bitrate_bps: Mapped[int | None] = mapped_column(BigInteger)


class Parent(Base):
    __tablename__ = "file_parents"
    child_file_id: Mapped[int] = mapped_column(ForeignKey("files.id"), primary_key=True)
    parent_file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id"), primary_key=True, index=True
    )


class Filename(Base):
    __tablename__ = "file_filenames"
    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    filename: Mapped[str] = mapped_column(Text, primary_key=True)


class Origin(Base):
    """Where a file came from: a site name, a page URL, or a magnet link."""

    __tablename__ = "file_origins"
    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    origin: Mapped[str] = mapped_column(Text, primary_key=True, index=True)


class RenameEvent(Base):
    __tablename__ = "rename_events"
    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"), index=True)
    previous_filename: Mapped[str] = mapped_column(Text)
    new_filename: Mapped[str] = mapped_column(Text)
    completed_at: Mapped[int] = mapped_column(BigInteger)  # UTC microseconds since 1970


def _schema() -> list[str]:
    dialect = sqlite.dialect()
    statements: list[str] = []
    for table in Base.metadata.sorted_tables:
        statements.append(str(CreateTable(table).compile(dialect=dialect)))
        statements.extend(str(CreateIndex(i).compile(dialect=dialect)) for i in table.indexes)
    return statements


def upgrade(path: Path) -> None:
    """Create the schema in a new database, or bring an older one up to date, in one go."""
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        version: int = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"{path} was written by a newer Videx (schema {version})")
        conn.execute("PRAGMA foreign_keys = OFF")  # Tables are rebuilt; checked at the end.
        conn.execute("BEGIN IMMEDIATE")
        try:
            _migrate(conn)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def _migrate(conn: sqlite3.Connection) -> None:
    copied = {t.name: [c.name for c in t.columns] for t in Base.metadata.sorted_tables}
    legacy.migrate(conn, _schema(), copied)
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("the upgraded catalog has broken references")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _on_connect(connection: sqlite3.Connection, _: ConnectionPoolEntry) -> None:
    connection.isolation_level = None  # SQLAlchemy's "begin" event below starts transactions.
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")


def _on_begin(connection: Connection) -> None:
    connection.exec_driver_sql("BEGIN IMMEDIATE")


type Sessions = sessionmaker[Session]


def open_catalog(path: Path) -> Sessions:
    upgrade(path)
    engine = create_engine(
        f"sqlite:///{path.as_posix()}",
        connect_args={"timeout": 5.0, "check_same_thread": False},
    )
    event.listen(engine, "connect", _on_connect)
    event.listen(engine, "begin", _on_begin)
    return sessionmaker(engine, expire_on_commit=False)
