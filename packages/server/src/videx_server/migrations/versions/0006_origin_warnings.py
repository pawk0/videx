"""Origin warnings: a note shown with every file from an origin (docs/SCHEMA.md section 3).

A table of its own rather than a column on ``origins``, so the locator rows stay as they are
and the migration needs no table rebuild.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "origin_warnings",
        sa.Column("origin_id", sa.Integer(), nullable=False),
        sa.Column("warning", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "length(trim(warning)) > 0", name=op.f("ck_origin_warnings_warning_nonblank")
        ),
        sa.ForeignKeyConstraint(
            ["origin_id"],
            ["origins.id"],
            name="fk_origin_warnings_origin_id_origins",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("origin_id", name="pk_origin_warnings"),
    )


def downgrade() -> None:
    op.drop_table("origin_warnings")
