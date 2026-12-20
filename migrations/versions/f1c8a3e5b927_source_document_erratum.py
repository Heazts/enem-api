"""Record when a source document comes from a catalogue erratum.

The INEP year pages sometimes link one booklet's answer key under another
booklet. ``data/metadata/errata.json`` names the right file on the official
host, pins its hash and records why. ``source_documents.erratum`` keeps that
record on the document itself, so the provenance of an answer says that its key
was not the file the page links, and why.

Revision ID: f1c8a3e5b927
Revises: e4a7c1d9b302
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f1c8a3e5b927"
down_revision = "e4a7c1d9b302"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("source_documents") as batch:
        batch.add_column(sa.Column("erratum", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("source_documents") as batch:
        batch.drop_column("erratum")
