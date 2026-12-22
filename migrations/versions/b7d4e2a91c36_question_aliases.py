"""Keep the ids of questions that were joined into another one.

The same question used to be stored once per booklet colour whenever something
of the page leaked into its text. ``merge-duplicates`` joins such copies;
``question_aliases`` maps the id of each copy to the question that stayed, so an
id someone stored keeps working.

Revision ID: b7d4e2a91c36
Revises: f1c8a3e5b927
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b7d4e2a91c36"
down_revision = "f1c8a3e5b927"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The API and the importer create missing tables when they start, so this one
    # already exists if either ran before the migration.
    if not op.get_context().as_sql and sa.inspect(op.get_bind()).has_table("question_aliases"):
        return
    op.create_table(
        "question_aliases",
        sa.Column("old_id", sa.String(length=36), nullable=False),
        sa.Column("question_id", sa.String(length=36), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.ForeignKeyConstraint(["question_id"], ["questions.id"]),
        sa.PrimaryKeyConstraint("old_id"),
    )
    op.create_index("ix_question_aliases_question_id", "question_aliases", ["question_id"])


def downgrade() -> None:
    op.drop_index("ix_question_aliases_question_id", table_name="question_aliases")
    op.drop_table("question_aliases")
