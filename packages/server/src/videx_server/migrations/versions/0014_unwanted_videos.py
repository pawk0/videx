"""Videos marked as not wanted (docs/SCHEMA.md section 1).

A table of its own rather than a column on ``videos``, so the migration needs no rebuild of a
table others refer to. No video starts out marked.

Revision ID: 0014
Revises: 0013
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "unwanted_videos",
        sa.Column("video_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.id"],
            name="fk_unwanted_videos_video_id_videos",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("video_id", name="pk_unwanted_videos"),
    )


def downgrade() -> None:
    op.drop_table("unwanted_videos")
