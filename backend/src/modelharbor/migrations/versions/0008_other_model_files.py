"""Record the separate model files the source has beside an entry's own (issue 473).

Empty until the next update check, which also corrects an update recorded for such a file.
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade() -> None:
    op.add_column("artifact", sa.Column("update_others", sa.JSON(), nullable=True))
