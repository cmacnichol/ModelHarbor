"""Keep the context length an artifact's own files state (issue 449).

Empty for the artifacts that are there: the service reads it from the source on its next
worker passes (catalog/context_length.py).
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.add_column("artifact", sa.Column("context_length", sa.Integer(), nullable=True))
