"""Keep how many bytes an update's transfer left where they were (issue 320).

A job that ended before this has none: it transferred every file.
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    op.add_column("transfer_job", sa.Column("bytes_kept", sa.BigInteger(), nullable=True))
