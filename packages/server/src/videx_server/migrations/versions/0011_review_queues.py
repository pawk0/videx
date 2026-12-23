"""Saved review queues: lists being gone through one by one (docs/SCHEMA.md section 5).

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "review_queues",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("list_query", sa.Text(), nullable=False),
        sa.Column("item_ids_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('unidentified', 'compare')", name=op.f("ck_review_queues_kind")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_review_queues"),
        sqlite_autoincrement=True,
    )


def downgrade() -> None:
    op.drop_table("review_queues")
