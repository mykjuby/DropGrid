"""Pin safe recording identity for VK audio copies.

Revision ID: a7c9e1f3b5d7
Revises: c4e6a8b0d2f1
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "a7c9e1f3b5d7"
down_revision: str | None = "c4e6a8b0d2f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("campaigns", sa.Column("vk_audio_fingerprint", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("campaigns", "vk_audio_fingerprint")
