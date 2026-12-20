"""attach source evidence to curated taxonomy and question classifications

Revision ID: d3b9c84e7210
Revises: ad71f629c083
Create Date: 2026-12-04
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d3b9c84e7210"
down_revision: Union[str, None] = "ad71f629c083"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _add_source_fields(table_name: str, *, has_verification: bool = False) -> None:
    with op.batch_alter_table(table_name) as batch:
        batch.add_column(sa.Column("source_document_id", sa.String(length=36), nullable=True))
        batch.add_column(sa.Column("source_page", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            f"fk_{table_name}_source_document_id",
            "source_documents",
            ["source_document_id"],
            ["id"],
        )
        batch.create_index(
            f"ix_{table_name}_source_document_id",
            ["source_document_id"],
        )
        if has_verification:
            batch.add_column(sa.Column("verified_by", sa.String(length=120), nullable=True))
            batch.add_column(sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True))


def upgrade() -> None:
    with op.batch_alter_table("competencies") as batch:
        batch.add_column(sa.Column("source_page", sa.Integer(), nullable=True))

    with op.batch_alter_table("skills") as batch:
        batch.add_column(sa.Column("source_page", sa.Integer(), nullable=True))

    _add_source_fields("topics")
    _add_source_fields("question_disciplines", has_verification=True)
    _add_source_fields("question_topics", has_verification=True)
    _add_source_fields("question_skills", has_verification=True)


def _drop_source_fields(table_name: str, *, has_verification: bool = False) -> None:
    with op.batch_alter_table(table_name) as batch:
        if has_verification:
            batch.drop_column("verified_at")
            batch.drop_column("verified_by")
        batch.drop_index(f"ix_{table_name}_source_document_id")
        batch.drop_constraint(f"fk_{table_name}_source_document_id", type_="foreignkey")
        batch.drop_column("source_page")
        batch.drop_column("source_document_id")


def downgrade() -> None:
    _drop_source_fields("question_skills", has_verification=True)
    _drop_source_fields("question_topics", has_verification=True)
    _drop_source_fields("question_disciplines", has_verification=True)
    _drop_source_fields("topics")

    with op.batch_alter_table("skills") as batch:
        batch.drop_column("source_page")

    with op.batch_alter_table("competencies") as batch:
        batch.drop_column("source_page")
