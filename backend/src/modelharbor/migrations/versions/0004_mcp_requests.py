"""Move requests back to automatic placement, and who asked for a download (issues 395, 396).

A move request with no tier asks for automatic placement. A requested download records its
requester, so that an MCP client can withdraw its own; a waiting one an older build made is
read from its reason, which the service wrote.
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"

job = sa.table("transfer_job", *map(sa.column, ("rule", "reason", "requester")))


def upgrade() -> None:
    with op.batch_alter_table("move_request") as batch:
        batch.alter_column("tier_id", existing_type=sa.Integer(), nullable=True)
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("transfer_job")}
    if "requester" not in have:   # there when a database without its version is taken over
        op.add_column("transfer_job", sa.Column("requester", sa.String(20), nullable=True))
    for source, by in (("api", "an API client"), ("mcp", "an MCP client")):
        op.execute(job.update().where(job.c.rule == "download-request",
                                      job.c.reason.like(f"Download asked for by {by}%"))
                   .values(requester=source))
