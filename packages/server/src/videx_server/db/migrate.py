"""Run Alembic migrations programmatically against the catalog database."""

from alembic import command
from alembic.config import Config

from videx_server.db.engine import Database


def alembic_config() -> Config:
    config = Config()
    config.set_main_option("script_location", "videx_server:migrations")
    return config


def upgrade(database: Database, revision: str = "head") -> None:
    config = alembic_config()
    # Migrations use the write engine so each runs under BEGIN IMMEDIATE with foreign keys on.
    with database.write_engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)
        connection.commit()
