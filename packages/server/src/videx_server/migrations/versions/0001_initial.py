"""Initial catalog schema (docs/SCHEMA.md).

Revision ID: 0001
Revises:
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from videx_server.db.models import UtcMicros

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ASSESSMENTS = "'unreviewed', 'kept', 'needs_upgrade', 'superseded', 'rejected'"
DERIVATIONS = "'reencode', 'remux', 'clip_extraction', 'assembly', 'other_unknown'"


def upgrade() -> None:
    op.create_table(
        "videos",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("clip_classification", sa.Text(), nullable=False),
        sa.Column("source_video_id", sa.Integer(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint("length(trim(name)) > 0", name=op.f("ck_videos_name_nonblank")),
        sa.CheckConstraint(
            "clip_classification IN ('unknown', 'clip', 'not_clip')",
            name=op.f("ck_videos_clip_classification"),
        ),
        sa.CheckConstraint(
            "source_video_id IS NULL OR clip_classification = 'clip'",
            name=op.f("ck_videos_source_requires_clip"),
        ),
        sa.CheckConstraint(
            "source_video_id IS NULL OR source_video_id <> id",
            name=op.f("ck_videos_source_not_self"),
        ),
        sa.CheckConstraint("revision >= 1", name=op.f("ck_videos_revision_positive")),
        sa.ForeignKeyConstraint(
            ["source_video_id"],
            ["videos.id"],
            name="fk_videos_source_video_id_videos",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_videos"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_videos_source_video_id", "videos", ["source_video_id"])

    op.create_table(
        "video_components",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.Integer(), nullable=False),
        sa.Column("component_video_id", sa.Integer(), nullable=False),
        sa.Column("position", sa.BigInteger(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.UniqueConstraint("video_id", "position", name="uq_video_components_position"),
        sa.CheckConstraint(
            "video_id <> component_video_id", name=op.f("ck_video_components_not_self")
        ),
        sa.CheckConstraint("position >= 0", name=op.f("ck_video_components_position_nonnegative")),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.id"],
            name="fk_video_components_video_id_videos",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["component_video_id"],
            ["videos.id"],
            name="fk_video_components_component_video_id_videos",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_video_components"),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_video_components_component_video_id", "video_components", ["component_video_id"]
    )

    op.create_table(
        "files",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.Integer(), nullable=True),
        sa.Column("hash_algorithm", sa.Text(), nullable=True),
        sa.Column("full_hash", sa.Text(), nullable=True),
        sa.Column("byte_size", sa.BigInteger(), nullable=True),
        sa.Column("assessment", sa.Text(), nullable=False),
        sa.Column("derivation_type", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("flaws", sa.Text(), nullable=True),
        sa.Column("duration_us", sa.BigInteger(), nullable=True),
        sa.Column("container", sa.Text(), nullable=True),
        sa.Column("video_codec", sa.Text(), nullable=True),
        sa.Column("width", sa.BigInteger(), nullable=True),
        sa.Column("height", sa.BigInteger(), nullable=True),
        sa.Column("scan_type", sa.Text(), nullable=True),
        sa.Column("bitrate_bps", sa.BigInteger(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "(hash_algorithm IS NULL) = (full_hash IS NULL)", name=op.f("ck_files_hash_paired")
        ),
        sa.CheckConstraint(
            "hash_algorithm IS NULL OR hash_algorithm = 'blake3'", name=op.f("ck_files_algorithm")
        ),
        sa.CheckConstraint(
            "full_hash IS NULL OR (length(full_hash) = 64 AND full_hash NOT GLOB '*[^0-9a-f]*')",
            name=op.f("ck_files_full_hash_format"),
        ),
        sa.CheckConstraint(
            "byte_size IS NULL OR byte_size >= 0", name=op.f("ck_files_byte_size_nonnegative")
        ),
        sa.CheckConstraint(f"assessment IN ({ASSESSMENTS})", name=op.f("ck_files_assessment")),
        sa.CheckConstraint(
            f"derivation_type IS NULL OR derivation_type IN ({DERIVATIONS})",
            name=op.f("ck_files_derivation_type"),
        ),
        sa.CheckConstraint(
            "duration_us IS NULL OR duration_us >= 0", name=op.f("ck_files_duration_nonnegative")
        ),
        sa.CheckConstraint(
            "container IS NULL OR length(trim(container)) > 0", name=op.f("ck_files_container")
        ),
        sa.CheckConstraint(
            "video_codec IS NULL OR length(trim(video_codec)) > 0",
            name=op.f("ck_files_video_codec"),
        ),
        sa.CheckConstraint(
            "(width IS NULL) = (height IS NULL)", name=op.f("ck_files_dimensions_paired")
        ),
        sa.CheckConstraint(
            "width IS NULL OR (width > 0 AND height > 0)", name=op.f("ck_files_dimensions_positive")
        ),
        sa.CheckConstraint(
            "scan_type IS NULL OR scan_type IN ('progressive', 'interlaced')",
            name=op.f("ck_files_scan_type"),
        ),
        sa.CheckConstraint(
            "bitrate_bps IS NULL OR bitrate_bps > 0", name=op.f("ck_files_bitrate_positive")
        ),
        sa.CheckConstraint("revision >= 1", name=op.f("ck_files_revision_positive")),
        sa.UniqueConstraint(
            "hash_algorithm", "full_hash", "byte_size", name="uq_files_fingerprint"
        ),
        sa.ForeignKeyConstraint(
            ["video_id"], ["videos.id"], name="fk_files_video_id_videos", ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_files"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_files_video_id", "files", ["video_id"])
    op.create_index("ix_files_assessment", "files", ["assessment"])
    op.create_index("ix_files_duration_us", "files", ["duration_us"])

    op.create_table(
        "file_parents",
        sa.Column("child_file_id", sa.Integer(), nullable=False),
        sa.Column("parent_file_id", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "child_file_id <> parent_file_id", name=op.f("ck_file_parents_not_self")
        ),
        sa.ForeignKeyConstraint(
            ["child_file_id"],
            ["files.id"],
            name="fk_file_parents_child_file_id_files",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["parent_file_id"],
            ["files.id"],
            name="fk_file_parents_parent_file_id_files",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("child_file_id", "parent_file_id", name="pk_file_parents"),
    )
    op.create_index("ix_file_parents_parent_file_id", "file_parents", ["parent_file_id"])

    op.create_table(
        "origins",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.CheckConstraint("kind IN ('website', 'url', 'magnet')", name=op.f("ck_origins_kind")),
        sa.CheckConstraint(
            "length(value) > 0 AND value = trim(value)", name=op.f("ck_origins_value_trimmed")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_origins"),
        sa.UniqueConstraint("kind", "value", name="uq_origins_locator"),
        sqlite_autoincrement=True,
    )

    op.create_table(
        "file_origins",
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("origin_id", sa.Integer(), nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("added_at", UtcMicros(), nullable=False),
        sa.ForeignKeyConstraint(
            ["file_id"], ["files.id"], name="fk_file_origins_file_id_files", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["origin_id"],
            ["origins.id"],
            name="fk_file_origins_origin_id_origins",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("file_id", "origin_id", name="pk_file_origins"),
    )
    op.create_index("ix_file_origins_origin_id", "file_origins", ["origin_id"])

    op.create_table(
        "file_filenames",
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(filename) > 0", name=op.f("ck_file_filenames_filename_nonempty")
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_file_filenames_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("file_id", "filename", name="pk_file_filenames"),
    )

    op.create_table(
        "file_origin_filenames",
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("origin_id", sa.Integer(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["file_id", "origin_id"],
            ["file_origins.file_id", "file_origins.origin_id"],
            name="fk_file_origin_filenames_association",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["file_id", "filename"],
            ["file_filenames.file_id", "file_filenames.filename"],
            name="fk_file_origin_filenames_filename",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "file_id", "origin_id", "filename", name="pk_file_origin_filenames"
        ),
    )
    op.create_index(
        "ix_file_origin_filenames_file_filename", "file_origin_filenames", ["file_id", "filename"]
    )

    op.create_table(
        "rename_events",
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("previous_filename", sa.Text(), nullable=False),
        sa.Column("new_filename", sa.Text(), nullable=False),
        sa.Column("completed_at", UtcMicros(), nullable=False),
        sa.CheckConstraint(
            "length(previous_filename) > 0", name=op.f("ck_rename_events_previous_nonempty")
        ),
        sa.CheckConstraint("length(new_filename) > 0", name=op.f("ck_rename_events_new_nonempty")),
        sa.CheckConstraint(
            "previous_filename <> new_filename", name=op.f("ck_rename_events_names_differ")
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_rename_events_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("event_id", name="pk_rename_events"),
    )
    op.create_index(
        "ix_rename_events_history", "rename_events", ["file_id", "completed_at", "event_id"]
    )

    op.create_table(
        "operation_receipts",
        sa.Column("operation_id", sa.Text(), nullable=False),
        sa.Column("operation_kind", sa.Text(), nullable=False),
        sa.Column("request_digest", sa.Text(), nullable=False),
        sa.Column("result_json", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("operation_id", name="pk_operation_receipts"),
    )

    op.create_table(
        "browser_sessions",
        sa.Column("token_digest", sa.Text(), nullable=False),
        sa.Column("credential_generation", sa.Text(), nullable=False),
        sa.Column("created_at", UtcMicros(), nullable=False),
        sa.Column("expires_at", UtcMicros(), nullable=False),
        sa.CheckConstraint(
            "expires_at > created_at", name=op.f("ck_browser_sessions_expiry_after_creation")
        ),
        sa.PrimaryKeyConstraint("token_digest", name="pk_browser_sessions"),
    )
    op.create_index("ix_browser_sessions_expires_at", "browser_sessions", ["expires_at"])


def downgrade() -> None:
    for table in (
        "browser_sessions",
        "operation_receipts",
        "rename_events",
        "file_origin_filenames",
        "file_filenames",
        "file_origins",
        "origins",
        "file_parents",
        "files",
        "video_components",
        "videos",
    ):
        op.drop_table(table)
