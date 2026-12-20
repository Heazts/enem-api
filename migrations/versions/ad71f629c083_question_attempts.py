"""track anonymous question responses

Revision ID: ad71f629c083
Revises: 9c2d1f7a4b81
Create Date: 2026-12-04
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "ad71f629c083"
down_revision: Union[str, None] = "9c2d1f7a4b81"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "question_attempts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("question_id", sa.String(length=36), nullable=False),
        sa.Column("participant_hash", sa.String(length=64), nullable=False),
        sa.Column("selected_answer", sa.String(length=1), nullable=False),
        sa.Column("is_correct", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "selected_answer in ('A','B','C','D','E')",
            name="ck_attempt_selected_answer",
        ),
        sa.ForeignKeyConstraint(["question_id"], ["questions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("question_id", "participant_hash", name="uq_attempt_question_participant"),
    )
    op.create_index("ix_question_attempts_question_id", "question_attempts", ["question_id"])


def downgrade() -> None:
    op.drop_index("ix_question_attempts_question_id", table_name="question_attempts")
    op.drop_table("question_attempts")
