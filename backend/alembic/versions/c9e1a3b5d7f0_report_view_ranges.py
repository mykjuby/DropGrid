"""Persist configurable report view ranges; preserve existing 0/300 reports."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c9e1a3b5d7f0"
down_revision: str | None = "b8d0f2a4c6e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "campaign_reports", sa.Column("min_views", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column(
        "campaign_reports",
        sa.Column("view_threshold", sa.Integer(), server_default="300", nullable=False),
    )
    op.create_check_constraint(
        "view_bounds_valid", "campaign_reports", "min_views >= 0 AND view_threshold > min_views"
    )


def downgrade() -> None:
    op.drop_constraint("view_bounds_valid", "campaign_reports", type_="check")
    op.drop_column("campaign_reports", "view_threshold")
    op.drop_column("campaign_reports", "min_views")
