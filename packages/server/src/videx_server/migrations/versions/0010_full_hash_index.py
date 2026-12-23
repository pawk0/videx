"""An index that serves file lookups by hash prefix (docs/SCHEMA.md section 2).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-23
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_files_full_hash", "files", ["full_hash"])


def downgrade() -> None:
    op.drop_index("ix_files_full_hash", table_name="files")
