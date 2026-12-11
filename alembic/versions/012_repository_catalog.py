"""Persist the admin repository catalog and open PR snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "012_repository_catalog"
down_revision = "011_run_comment_cleanup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "repository_spaces",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("login", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("app_id", sa.BigInteger()),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_repository_spaces_owner_id", "repository_spaces", ["owner_id"])
    op.create_table(
        "repository_catalog_entries",
        sa.Column(
            "space_id",
            sa.String(128),
            sa.ForeignKey("repository_spaces.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("full_name", sa.String(255), primary_key=True),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("open_pr_count", sa.Integer()),
        sa.Column("open_prs", postgresql.JSONB()),
    )


def downgrade() -> None:
    op.drop_table("repository_catalog_entries")
    op.drop_index("ix_repository_spaces_owner_id", table_name="repository_spaces")
    op.drop_table("repository_spaces")
