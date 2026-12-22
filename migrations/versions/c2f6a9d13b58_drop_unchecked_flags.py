"""Drop has_table and has_equation, which nothing ever filled in.

Both were false for every question, tables and equations included, so the API
stated something nobody had checked.

Revision ID: c2f6a9d13b58
Revises: b7d4e2a91c36
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c2f6a9d13b58"
down_revision = "b7d4e2a91c36"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("questions", "has_equation")
    op.drop_column("questions", "has_table")


def downgrade() -> None:
    op.add_column("questions", sa.Column("has_table", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("questions", sa.Column("has_equation", sa.Boolean(), server_default=sa.false(), nullable=False))
