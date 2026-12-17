"""A version for each group of the collector's checks (docs/SCHEMA.md section 2).

``file_detection_sets`` gets a version and completeness for the probe checks and for the read
checks in place of its one ``detector_version`` and ``complete``. Each existing set takes its
version and completeness for both groups: a complete set ran every check of both, and an
incomplete one may have missed checks of either, so both stay incomplete until a collection
runs them.

SQLite cannot drop columns used by a CHECK constraint, so the table is rebuilt like
``file_detections`` in ``0003`` and ``0004``. ``file_detections`` refers to it, and dropping it
with foreign keys on would delete those rows, so both tables are copied aside, dropped, created
again under their own names (which keeps their DDL the same as a new catalog's), and filled
from the copies.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-16
"""

from collections.abc import Callable, Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The codes as of this revision; adding a code needs a migration that rebuilds the check.
CODES = (
    "'zero_filled_blocks', 'truncated', 'timestamp_gaps', 'missing_fragments', "
    "'continuity_breaks', 'audio_missing', 'audio_video_length_mismatch', 'mixed_interlacing'"
)


def _group_columns(group: str) -> list[sa.Column[int] | sa.Column[bool]]:
    return [
        sa.Column(f"{group}_version", sa.Integer(), nullable=True),
        sa.Column(f"{group}_complete", sa.Boolean(), nullable=True),
    ]


def _group_checks(group: str) -> list[sa.CheckConstraint]:
    return [
        sa.CheckConstraint(
            f"{group}_version >= 1",
            name=op.f(f"ck_file_detection_sets_{group}_version_positive"),
        ),
        sa.CheckConstraint(
            f"{group}_complete IN (0, 1)",
            name=op.f(f"ck_file_detection_sets_{group}_complete_boolean"),
        ),
        sa.CheckConstraint(
            f"({group}_version IS NULL) = ({group}_complete IS NULL)",
            name=op.f(f"ck_file_detection_sets_{group}_run"),
        ),
    ]


def _create_grouped_sets() -> None:
    op.create_table(
        "file_detection_sets",
        sa.Column("file_id", sa.Integer(), nullable=False),
        *_group_columns("probe"),
        *_group_columns("read"),
        *_group_checks("probe"),
        *_group_checks("read"),
        sa.CheckConstraint(
            "probe_version IS NOT NULL OR read_version IS NOT NULL",
            name=op.f("ck_file_detection_sets_some_group_ran"),
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_file_detection_sets_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("file_id", name="pk_file_detection_sets"),
    )


def _create_single_version_sets() -> None:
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


def _create_detections() -> None:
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


def _rebuild(create_sets: Callable[[], None], fill_sets: str) -> None:
    """Copy both tables aside, create them again, the sets with ``create_sets``, and fill
    them: the sets by ``fill_sets``, from ``file_detection_sets_copy``."""
    op.execute(
        "CREATE TEMPORARY TABLE file_detection_sets_copy AS SELECT * FROM file_detection_sets"
    )
    op.execute(
        "CREATE TEMPORARY TABLE file_detections_copy AS"
        " SELECT file_id, code, details, dismissed FROM file_detections"
    )
    op.drop_index("ix_file_detections_code", table_name="file_detections")
    op.drop_table("file_detections")
    op.drop_table("file_detection_sets")
    create_sets()
    _create_detections()
    op.execute(fill_sets)
    op.execute(
        "INSERT INTO file_detections (file_id, code, details, dismissed)"
        " SELECT file_id, code, details, dismissed FROM file_detections_copy"
    )
    op.execute("DROP TABLE file_detections_copy")
    op.execute("DROP TABLE file_detection_sets_copy")


def upgrade() -> None:
    _rebuild(
        _create_grouped_sets,
        "INSERT INTO file_detection_sets"
        " (file_id, probe_version, probe_complete, read_version, read_complete)"
        " SELECT file_id, detector_version, complete, detector_version, complete"
        " FROM file_detection_sets_copy",
    )


def downgrade() -> None:
    # One version for both groups: the older of the two, complete only when both groups ran
    # every check.
    _rebuild(
        _create_single_version_sets,
        "INSERT INTO file_detection_sets (file_id, detector_version, complete)"
        " SELECT file_id,"
        " min(coalesce(probe_version, read_version), coalesce(read_version, probe_version)),"
        " coalesce(probe_complete, 0) AND coalesce(read_complete, 0)"
        " FROM file_detection_sets_copy",
    )
