"""A dependency can be a codec or a voice file (issue 471).

SQLite keeps the kind as text without a check, so only PostgreSQL has a type to extend.
"""

from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TYPE dependencykind ADD VALUE IF NOT EXISTS 'codec'")
        op.execute("ALTER TYPE dependencykind ADD VALUE IF NOT EXISTS 'voice'")
