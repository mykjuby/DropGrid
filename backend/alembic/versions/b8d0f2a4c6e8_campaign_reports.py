"""Saved campaign view reports.

Revision ID: b8d0f2a4c6e8
Revises: a7c9e1f3b5d7
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "b8d0f2a4c6e8"
down_revision: str | None = "a7c9e1f3b5d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "campaign_reports",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("campaign_id", sa.UUID(), nullable=False),
        sa.Column("campaign_name", sa.String(200), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(40)),
        sa.Column("duplicates_omitted", sa.Integer(), nullable=False),
        sa.Column("entries", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "state IN ('collecting', 'ready', 'failed')",
            name=op.f("ck_campaign_reports_state_valid"),
        ),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_campaign_reports_campaign_created", "campaign_reports", ["campaign_id", "created_at"]
    )
    op.create_index(
        "ix_campaign_reports_collecting",
        "campaign_reports",
        ["campaign_id"],
        unique=True,
        postgresql_where=sa.text("state = 'collecting'"),
    )


def downgrade() -> None:
    op.drop_table("campaign_reports")
