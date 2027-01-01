"""Keep what a front door last said of the engines behind it (issue 321).

Unset until its agent reports it: the front door has not said.
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade() -> None:
    op.add_column("engine_status", sa.Column("behind", sa.JSON(), nullable=True))
