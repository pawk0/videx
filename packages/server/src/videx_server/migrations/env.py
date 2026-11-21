"""Alembic environment: migrations run against the connection supplied by
``videx_server.db.migrate`` so foreign-key and transaction settings match the server."""

from alembic import context
from sqlalchemy.engine import Connection

from videx_server.db.models import Base

config = context.config
connection = config.attributes.get("connection")
if not isinstance(connection, Connection):
    raise RuntimeError("run migrations through videx_server.db.migrate")

context.configure(
    connection=connection,
    target_metadata=Base.metadata,
    render_as_batch=True,
    compare_type=True,
)
with context.begin_transaction():
    context.run_migrations()
