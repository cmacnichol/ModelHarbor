"""What a speech model needs beside its own files (issue 472).

Empty until the next update check or download of the entry.
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    op.add_column("artifact", sa.Column("sound_needs", sa.String(20), nullable=True))
