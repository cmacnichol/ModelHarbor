"""Keep the memory that each token of an artifact's context takes (issue 464).

Empty for the artifacts that are there, those with a recorded context length included: the
service reads their files at the source once more on its next worker passes
(catalog/context_length.py).
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade() -> None:
    op.add_column("artifact", sa.Column("context_bytes_per_token", sa.Integer(), nullable=True))
