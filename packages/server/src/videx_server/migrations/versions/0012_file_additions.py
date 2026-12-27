"""When each file was added to the catalog (docs/SCHEMA.md section 2).

A table of its own rather than columns on ``files``, so the migration needs no rebuild of the
table nearly every other one refers to. Files already in the catalog get the date of their
earliest origin, marked as an estimate; those without an origin get none.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "file_additions",
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("added_at", sa.BigInteger(), nullable=False),
        sa.Column("estimated", sa.Boolean(), nullable=False),
        sa.CheckConstraint("estimated IN (0, 1)", name=op.f("ck_file_additions_estimated_boolean")),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_file_additions_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("file_id", name="pk_file_additions"),
    )
    op.execute(
        "INSERT INTO file_additions (file_id, added_at, estimated)"
        " SELECT file_id, MIN(added_at), 1 FROM file_origins GROUP BY file_id"
    )


def downgrade() -> None:
    op.drop_table("file_additions")
