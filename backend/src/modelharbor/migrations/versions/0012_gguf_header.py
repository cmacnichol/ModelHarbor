"""Keep what the headers of GGUF files say, by the files' hashes (issue 377).

Empty at first: the service reads them at the source, for the entries that are there on its
next worker passes (catalog/on_demand.py).
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade() -> None:
    op.create_table(
        "gguf_header",
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("architecture", sa.String(100), nullable=True),
        sa.Column("table_bytes", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("sha256"))
