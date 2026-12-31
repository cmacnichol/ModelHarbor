"""Keep which files of its lock a copy still lacks, and which ones a claim was given (issue 455).

Empty for the rows that are there: every copy has the files its lock lists, and every job was
given the whole lock.
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    for table, name in (("copy", "missing_files"), ("transfer_job", "files")):
        # There when a database without its version is taken over.
        if name not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}:
            op.add_column(table, sa.Column(name, sa.JSON(), nullable=True))
