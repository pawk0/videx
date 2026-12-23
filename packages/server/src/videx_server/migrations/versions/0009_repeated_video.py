"""The ``repeated_video`` detected-issue code (docs/SCHEMA.md section 2).

SQLite cannot change a CHECK constraint in place, so ``file_detections`` is rebuilt as in
``0003``, ``0004`` and ``0008``.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The codes as of this revision; adding a code needs a migration that rebuilds the check.
OLD_CODES = (
    "'unreadable', 'zero_filled_blocks', 'truncated', 'timestamp_gaps', 'missing_fragments', "
    "'continuity_breaks', 'audio_missing', 'audio_video_length_mismatch', 'mixed_interlacing'"
)
CODES = OLD_CODES.replace("'audio_missing'", "'repeated_video', 'audio_missing'")


def _rebuild(codes: str) -> None:
    op.execute(
        "CREATE TEMPORARY TABLE file_detections_copy AS"
        " SELECT file_id, code, details, dismissed FROM file_detections"
    )
    op.drop_index("ix_file_detections_code", table_name="file_detections")
    op.drop_table("file_detections")
    op.create_table(
        "file_detections",
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("details", sa.Text(), nullable=False),
        sa.Column("dismissed", sa.Boolean(), nullable=False),
        sa.CheckConstraint(f"code IN ({codes})", name=op.f("ck_file_detections_code")),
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
    op.execute(
        "INSERT INTO file_detections (file_id, code, details, dismissed)"
        " SELECT file_id, code, details, dismissed FROM file_detections_copy"
    )
    op.execute("DROP TABLE file_detections_copy")


def upgrade() -> None:
    _rebuild(CODES)


def downgrade() -> None:
    # The old check refuses the new code, so those detections go, and their sets no longer hold
    # everything the read checks found.
    op.execute(
        "UPDATE file_detection_sets SET read_complete = 0 WHERE file_id IN"
        " (SELECT file_id FROM file_detections WHERE code = 'repeated_video')"
    )
    op.execute("DELETE FROM file_detections WHERE code = 'repeated_video'")
    _rebuild(OLD_CODES)
