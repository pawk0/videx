from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from videx_server.db.engine import Database
from videx_server.db.migrate import upgrade
from videx_server.db.models import Base


def test_migrations_match_models(tmp_path: Path) -> None:
    database = Database(tmp_path / "catalog.sqlite3")
    try:
        upgrade(database)
        with database.read_engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"compare_type": True})
            assert compare_metadata(context, Base.metadata) == []
    finally:
        database.dispose()


def test_foreign_keys_are_enforced(tmp_path: Path) -> None:
    database = Database(tmp_path / "catalog.sqlite3")
    try:
        upgrade(database)
        with database.read_engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        database.dispose()
