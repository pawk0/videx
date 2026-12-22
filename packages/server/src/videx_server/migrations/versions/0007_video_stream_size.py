"""The size of each file's primary video stream (docs/SCHEMA.md section 2).

A table of its own rather than a column on ``files``, so the migration needs no rebuild of the
table nearly every other one refers to.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "file_video_streams",
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("byte_size > 0", name=op.f("ck_file_video_streams_byte_size_positive")),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_file_video_streams_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("file_id", name="pk_file_video_streams"),
    )


def downgrade() -> None:
    op.drop_table("file_video_streams")
