"""Create the schema in a new catalog, or rebuild one written by Videx 0.13 (Alembic revision
0001) without losing what it holds.

Version 0.14 dropped retry receipts, browser sessions and revision counters, and keeps origins
as plain text on each file. Origin labels, notes and per-origin filenames have no column any
more, so they are appended to the file's notes. Every table is rebuilt from rows read into
memory; the AUTOINCREMENT counters are restored so deleted video numbers stay unused.
"""

import sqlite3
from collections.abc import Mapping, Sequence

_OLD_TABLES = (  # Children first.
    "rename_events",
    "file_origin_filenames",
    "file_origins",
    "origins",
    "file_filenames",
    "file_parents",
    "files",
    "video_components",
    "videos",
    "operation_receipts",
    "browser_sessions",
    "alembic_version",
)
_ORIGINS = """
SELECT fo.file_id, o.value, fo.label, fo.notes,
       (SELECT group_concat(n.filename, ', ') FROM file_origin_filenames n
        WHERE n.file_id = fo.file_id AND n.origin_id = fo.origin_id)
FROM file_origins fo JOIN origins o ON o.id = fo.origin_id ORDER BY fo.file_id, o.value
"""


def migrate(
    conn: sqlite3.Connection, schema: Sequence[str], copied: Mapping[str, Sequence[str]]
) -> None:
    """``schema`` creates the new tables; ``copied`` names each table kept with its columns."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "alembic_version" in tables:
        _rebuild(conn, schema, copied)
    elif tables - {"sqlite_sequence"}:
        raise RuntimeError("this database is not a Videx catalog")
    else:
        for statement in schema:
            conn.execute(statement)


def _rebuild(
    conn: sqlite3.Connection, schema: Sequence[str], copied: Mapping[str, Sequence[str]]
) -> None:
    if conn.execute("SELECT version_num FROM alembic_version").fetchall() != [("0001",)]:
        raise RuntimeError("this catalog's Alembic revision is not 0001; upgrade to 0.13 first")
    sequences = conn.execute("SELECT name, seq FROM sqlite_sequence").fetchall()
    kept = [t for t in copied if t != "file_origins"]
    rows = {t: conn.execute(f"SELECT {', '.join(copied[t])} FROM {t}").fetchall() for t in kept}  # noqa: S608 — names are constants
    origins: list[tuple[int, str, str | None, str | None, str | None]] = conn.execute(
        _ORIGINS
    ).fetchall()
    for table in _OLD_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for statement in schema:
        conn.execute(statement)
    for table, values in rows.items():
        marks = ", ".join("?" * len(copied[table]))
        conn.executemany(f"INSERT INTO {table} VALUES ({marks})", values)  # noqa: S608 — constant
    _fold_origins(conn, origins)
    conn.execute("DELETE FROM sqlite_sequence")
    conn.executemany(
        "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
        [(name, seq) for name, seq in sequences if name in ("videos", "files")],
    )


def _fold_origins(
    conn: sqlite3.Connection, origins: list[tuple[int, str, str | None, str | None, str | None]]
) -> None:
    """Origins become plain text; their old labels, notes and name links go into file notes."""
    conn.executemany(
        "INSERT OR IGNORE INTO file_origins (file_id, origin) VALUES (?, ?)",
        [(file_id, value) for file_id, value, *_ in origins],
    )
    for file_id, value, label, notes, names in origins:
        details = [f"({label})" if label else "", notes or "", f"names: {names}" if names else ""]
        if any(details):
            line = " ".join(["Origin", value, *filter(None, details)])
            conn.execute(
                "UPDATE files SET notes = coalesce(notes || char(10), '') || ? WHERE id = ?",
                (line, file_id),
            )
