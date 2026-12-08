"""Detected issues: a set per file and its coded rows (docs/SCHEMA.md section 2).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The codes as of this revision; adding a code needs a migration that rebuilds the check.
CODES = (
    "'zero_filled_blocks', 'truncated', 'audio_missing', 'audio_video_length_mismatch', "
    "'mixed_interlacing'"
)


def upgrade() -> None:
    op.create_table(
        "file_detection_sets",
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("detector_version", sa.Integer(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "detector_version >= 1",
            name=op.f("ck_file_detection_sets_detector_version_positive"),
        ),
        sa.CheckConstraint(
            "complete IN (0, 1)", name=op.f("ck_file_detection_sets_complete_boolean")
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_file_detection_sets_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("file_id", name="pk_file_detection_sets"),
    )

    op.create_table(
        "file_detections",
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("details", sa.Text(), nullable=False),
        sa.Column("dismissed", sa.Boolean(), nullable=False),
        sa.CheckConstraint(f"code IN ({CODES})", name=op.f("ck_file_detections_code")),
        sa.CheckConstraint("json_valid(details)", name=op.f("ck_file_detections_details_json")),
        sa.CheckConstraint(
            "dismissed IN (0, 1)", name=op.f("ck_file_detections_dismissed_boolean")
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["file_detection_sets.file_id"],
            name="fk_file_detections_file_id_file_detection_sets",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("file_id", "code", name="pk_file_detections"),
    )
    op.create_index("ix_file_detections_code", "file_detections", ["code", "dismissed"])


def downgrade() -> None:
    op.drop_table("file_detections")
    op.drop_table("file_detection_sets")
