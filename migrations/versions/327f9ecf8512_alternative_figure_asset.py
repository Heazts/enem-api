"""alternative figure asset

Links an alternative to the diagram that is its content, for maths and science
questions whose choices are printed as figures rather than text.

Revision ID: 327f9ecf8512
Revises: 3e5ac495a0bf
Create Date: 2026-08-28 14:34:02.863524
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "327f9ecf8512"
down_revision: Union[str, None] = "3e5ac495a0bf"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Batch mode: SQLite cannot ALTER a table to add a foreign key, so Alembic
    # recreates the table and copies the rows. It is a no-op wrapper on
    # PostgreSQL, so the same migration serves both backends.
    with op.batch_alter_table("question_alternatives", schema=None) as batch_op:
        batch_op.add_column(sa.Column("asset_id", sa.String(length=36), nullable=True))
        batch_op.create_index(batch_op.f("ix_question_alternatives_asset_id"), ["asset_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_question_alternatives_asset_id",
            "question_assets",
            ["asset_id"],
            ["id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("question_alternatives", schema=None) as batch_op:
        batch_op.drop_constraint("fk_question_alternatives_asset_id", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_question_alternatives_asset_id"))
        batch_op.drop_column("asset_id")
