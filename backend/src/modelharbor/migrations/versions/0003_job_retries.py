"""Count the automatic retries of a transfer job (issue 422).

A job that failed before this has none, and stays failed for the user's Retry.
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.add_column("transfer_job", sa.Column("retries", sa.Integer(), nullable=True))
