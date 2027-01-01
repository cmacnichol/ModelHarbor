"""Keep which roles the front door behind an agent said it knows (issue 378).

Empty until it asks the next time.
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.add_column("agent", sa.Column("front_door_roles", sa.JSON(), nullable=True))
