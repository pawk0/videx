"""Phrases left out when names are compared for possible matches (docs/SCHEMA.md section 5).

Revision ID: 0013
Revises: 0012
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ignored_phrases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("phrase", sa.Text(), nullable=False),
        sa.Column("added_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "length(trim(phrase)) > 0", name=op.f("ck_ignored_phrases_phrase_nonblank")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_ignored_phrases"),
        sa.UniqueConstraint("phrase", name="uq_ignored_phrases_phrase"),
        sqlite_autoincrement=True,
    )


def downgrade() -> None:
    op.drop_table("ignored_phrases")
