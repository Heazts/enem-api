"""Record why a question image had to be re-rendered.

Images embedded in the INEP booklets are not always displayable as stored: CMYK
JPEGs come out with swapped colours, a ``/Decode [1 0]`` array means the bytes
are inverted, an SMask holds the transparency separately, and JPEG 2000 does not
render outside Safari. Those are re-rendered to PNG at import time, so the API
has to be able to say that the bytes it serves are derived rather than original.
``hash`` keeps pointing at the original embedded stream either way.

Revision ID: 5b1c7a2f9d04
Revises: 327f9ecf8512
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "5b1c7a2f9d04"
down_revision = "327f9ecf8512"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("question_assets", sa.Column("render_note", sa.String(length=120), nullable=True))


def downgrade() -> None:
    op.drop_column("question_assets", "render_note")
