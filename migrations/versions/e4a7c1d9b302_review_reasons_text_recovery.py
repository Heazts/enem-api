"""Record why a question is held for review, how its text was obtained, and
what each booklet's official key says about it.

``review_reasons`` keeps the blocking validation codes the importer found, so
the review queue no longer has to re-run the validator to explain itself.

``text_recovery`` marks questions whose text was read back through the glyph
names of the embedded font because the PDF carried no usable character map.
The API exposes it next to the source document, so a reader can tell recovered
text from text taken directly from the text layer.

``question_occurrences.official_letter`` stores the letter the official key of
each booklet gives the question. A logical question appears in every booklet
colour, so the keys can be compared; a disagreement blocks publication no
matter in which order the booklets were imported.

Revision ID: e4a7c1d9b302
Revises: d3b9c84e7210
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e4a7c1d9b302"
down_revision = "d3b9c84e7210"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("questions") as batch:
        batch.add_column(sa.Column("review_reasons", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("text_recovery", sa.String(length=40), nullable=True))
    with op.batch_alter_table("question_occurrences") as batch:
        batch.add_column(sa.Column("official_letter", sa.String(length=1), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("question_occurrences") as batch:
        batch.drop_column("official_letter")
    with op.batch_alter_table("questions") as batch:
        batch.drop_column("text_recovery")
        batch.drop_column("review_reasons")
