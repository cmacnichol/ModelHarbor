"""The schema as schema versions began (issue 343), and taking over a database from before.

A new database gets these tables. One that an earlier build made has most of them: startup then
added new tables and columns but no foreign key, and left the default it had filled a column
with. It is brought to exactly these tables, with every row kept.

The tables are written out, not imported from the models, because the models change after
this and this migration must not. Do not edit it: a change to the schema is a new migration.
"""

import logging

import sqlalchemy as sa
from alembic import op

from modelharbor.schema import SchemaError

revision = "0001"
down_revision = None

log = logging.getLogger("modelharbor.db")

first = sa.MetaData()
sa.Table(
    "agent", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("name", sa.String(60), nullable=False),
    sa.Column("token_sha256", sa.String(64), nullable=False),
    sa.Column("revoked", sa.Boolean(), nullable=False),
    sa.Column("created", sa.DateTime(timezone=True), nullable=False),
    sa.Column("last_seen", sa.DateTime(timezone=True)),
    sa.Column("last_hello", sa.DateTime(timezone=True)),
    sa.Column("last_ping", sa.DateTime(timezone=True)),
    sa.Column("ping_state", sa.String(20)),
    sa.Column("ping_job_id", sa.Integer()),
    sa.Column("active", sa.Boolean(), nullable=False),
    sa.Column("changed", sa.DateTime(timezone=True)),
    sa.Column("version", sa.String(40)),
    sa.Column("commit", sa.String(40)),
    sa.Column("commit_note", sa.String(100)),
    sa.Column("protocol", sa.Integer()),
    sa.Column("refused", sa.Boolean()),
    sa.Column("ops", sa.JSON()),
    sa.Column("os", sa.String(100)),
    sa.Column("tiers", sa.JSON()),
    sa.Column("engines", sa.JSON()),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("name"),
    sa.Index("ix_agent_token_sha256", "token_sha256"),
)
sa.Table(
    "setting", first,
    sa.Column("key", sa.String(60), nullable=False),
    sa.Column("value", sa.JSON(), nullable=False),
    sa.Column("updated", sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint("key"),
)
sa.Table(
    "engine_status", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("agent_id", sa.Integer()),
    sa.Column("engine", sa.String(60), nullable=False),
    sa.Column("type", sa.String(40), nullable=False),
    sa.Column("url", sa.String(500)),
    sa.Column("ui_url", sa.String(500)),
    sa.Column("activity", sa.String(20)),
    sa.Column("loads", sa.String(20)),
    sa.Column("capabilities", sa.JSON()),
    sa.Column("reachable", sa.Boolean(), nullable=False),
    sa.Column("error", sa.String(200)),
    sa.Column("seen", sa.DateTime(timezone=True), nullable=False),
    sa.Column("front_door", sa.String(60)),
    sa.Column("refresh_approval", sa.String(32)),
    sa.Column("approval_until", sa.DateTime(timezone=True)),
    sa.Column("refresh_claim", sa.String(32)),
    sa.Column("refresh_until", sa.DateTime(timezone=True)),
    sa.Column("discovery_polls", sa.Integer()),
    sa.Column("discovered", sa.JSON()),
    sa.Column("refreshed_change", sa.String(32)),
    sa.Column("answered", sa.DateTime(timezone=True)),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.Index("ix_engine_status_agent_id", "agent_id"),
)
sa.Table(
    "front_door_workload", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("agent_id", sa.Integer()),
    sa.Column("engine", sa.String(60), nullable=False),
    sa.Column("name", sa.String(100), nullable=False),
    sa.Column("alias", sa.String(100), nullable=False),
    sa.Column("draft", sa.String(100)),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.Index("ix_front_door_workload_agent_id", "agent_id"),
)
sa.Table(
    "tier", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("name", sa.String(40), nullable=False),
    sa.Column("level", sa.Integer(), nullable=False),
    sa.Column("role", sa.String(20), nullable=False, default="ready"),
    sa.Column("host", sa.String(100), nullable=False),
    sa.Column("root", sa.String(500), nullable=False),
    sa.Column("folder", sa.String(200)),
    sa.Column("local_root", sa.String(500)),
    sa.Column("local_agent", sa.Boolean(), nullable=False, default=False),
    sa.Column("agent_id", sa.Integer()),
    sa.Column("marker_id", sa.String(36)),
    sa.Column("serving_change", sa.String(32)),
    sa.Column("views_claim", sa.String(32)),
    sa.Column("views_until", sa.DateTime(timezone=True)),
    sa.Column("marker_written", sa.DateTime(timezone=True)),
    sa.Column("local_access", sa.JSON()),
    sa.Column("local_read_only", sa.Boolean(), nullable=False, default=False),
    sa.Column("budget_gb", sa.Float()),
    sa.Column("high_water", sa.Float(), nullable=False),
    sa.Column("low_water", sa.Float(), nullable=False),
    sa.Column("created", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("level BETWEEN 1 AND 10", name="ck_tier_level"),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("name"),
)
sa.Table(
    "artifact", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("alias", sa.String(100), nullable=False),
    sa.Column("superseded_by_id", sa.Integer()),
    sa.Column("source", sa.String(40), nullable=False),
    sa.Column("repo", sa.String(200), nullable=False),
    sa.Column("revision", sa.String(64)),
    sa.Column("format", sa.String(20), nullable=False),
    sa.Column("quantization", sa.String(40)),
    sa.Column("role", sa.String(20), nullable=False),
    sa.Column("license", sa.String(100)),
    sa.Column("personal_use", sa.Boolean(), nullable=False),
    sa.Column("total_bytes", sa.BigInteger()),
    sa.Column("model_type", sa.String(20)),
    sa.Column("include", sa.JSON()),
    sa.Column("engines", sa.JSON(), nullable=False),
    sa.Column("purpose", sa.JSON(), nullable=False),
    sa.Column("assigned_tier_id", sa.Integer()),
    sa.Column("protected", sa.Boolean(), nullable=False),
    sa.Column("archive_approved", sa.Boolean()),
    sa.Column("held", sa.Boolean(), nullable=False, default=False),
    sa.Column("folder", sa.String(300)),
    sa.Column("removed_at", sa.DateTime(timezone=True)),
    sa.Column("validation", sa.JSON()),
    sa.Column("notes", sa.String(2000)),
    sa.Column("user_note", sa.Text()),
    sa.Column("tags", sa.JSON()),
    sa.Column("incompatible_engines", sa.JSON()),
    sa.Column("compatible_engines", sa.JSON()),
    sa.Column("last_used", sa.DateTime(timezone=True)),
    sa.Column("created", sa.DateTime(timezone=True), nullable=False),
    sa.Column("update_state", sa.String(20)),
    sa.Column("update_revision", sa.String(64)),
    sa.Column("update_files", sa.JSON()),
    sa.Column("update_error", sa.String(500)),
    sa.Column("update_checked_at", sa.DateTime(timezone=True)),
    sa.Column("update_approved", sa.Boolean()),
    sa.Column("updated_by_user", sa.Boolean()),
    sa.Column("retired_by_user", sa.Boolean()),
    sa.ForeignKeyConstraint(["assigned_tier_id"], ["tier.id"]),
    sa.ForeignKeyConstraint(["superseded_by_id"], ["artifact.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("alias", "revision"),
    sa.Index("ix_artifact_alias", "alias"),
    sa.Index("ix_artifact_repo", "repo"),
    sa.Index("uq_artifact_current_alias", "alias", unique=True,
             sqlite_where=sa.text("superseded_by_id IS NULL"),
             postgresql_where=sa.text("superseded_by_id IS NULL")),
)
sa.Table(
    "scan", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("tier_id", sa.Integer(), nullable=False),
    sa.Column("state", sa.String(20), nullable=False),
    sa.Column("detail", sa.String(500)),
    sa.Column("found", sa.Integer(), nullable=False),
    sa.Column("created", sa.DateTime(timezone=True), nullable=False),
    sa.Column("finished", sa.DateTime(timezone=True)),
    sa.Column("agent_id", sa.Integer()),
    sa.Column("claim_id", sa.String(16)),
    sa.Column("lease_until", sa.DateTime(timezone=True)),
    sa.Column("report", sa.JSON()),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.ForeignKeyConstraint(["tier_id"], ["tier.id"]),
    sa.PrimaryKeyConstraint("id"),
)
sa.Table(
    "staging_cleanup", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("tier_id", sa.Integer(), nullable=False),
    sa.Column("folder", sa.String(200), nullable=False),
    sa.Column("since", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(["tier_id"], ["tier.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("tier_id", "folder"),
)
sa.Table(
    "tier_read_only", first,
    sa.Column("tier_id", sa.Integer(), nullable=False),
    sa.Column("agent_id", sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.ForeignKeyConstraint(["tier_id"], ["tier.id"]),
    sa.PrimaryKeyConstraint("tier_id", "agent_id"),
)
sa.Table(
    "artifact_file", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("path", sa.String(500), nullable=False),
    sa.Column("size", sa.BigInteger(), nullable=False),
    sa.Column("sha256", sa.String(64)),
    sa.Column("blob_id", sa.String(40)),
    sa.Column("required", sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("artifact_id", "path"),
)
sa.Table(
    "copy", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("tier_id", sa.Integer(), nullable=False),
    sa.Column("path", sa.String(500), nullable=False),
    sa.Column("state", sa.Enum("verified", "transferring", "partial", "missing",
              name="copystate"), nullable=False),
    sa.Column("bytes", sa.BigInteger()),
    sa.Column("verified_at", sa.DateTime(timezone=True)),
    sa.Column("discovery_id", sa.String(32)),
    sa.Column("path_mismatch", sa.Boolean()),
    sa.Column("extra_files", sa.JSON()),
    sa.Column("views", sa.JSON()),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.ForeignKeyConstraint(["tier_id"], ["tier.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("artifact_id", "tier_id"),
)
sa.Table(
    "dependency", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("requires_id", sa.Integer(), nullable=False),
    sa.Column("kind", sa.Enum("draft", "projector", "tokenizer", "adapter", "other",
              name="dependencykind"), nullable=False),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.ForeignKeyConstraint(["requires_id"], ["artifact.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("artifact_id", "requires_id"),
)
sa.Table(
    "engine_evidence", first,
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("engine_type", sa.String(40), nullable=False),
    sa.Column("lock", sa.String(64), nullable=False),
    sa.Column("seen", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"], ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("artifact_id", "engine_type"),
)
sa.Table(
    "engine_profile", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("host", sa.String(100), nullable=False),
    sa.Column("agent_id", sa.Integer()),
    sa.Column("engine", sa.String(40), nullable=False),
    sa.Column("name", sa.String(100), nullable=False),
    sa.Column("artifact_id", sa.Integer()),
    sa.Column("active", sa.Boolean(), nullable=False),
    sa.Column("settings", sa.JSON()),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("host", "engine", "name"),
)
sa.Table(
    "engine_state", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("agent_id", sa.Integer()),
    sa.Column("engine", sa.String(60), nullable=False),
    sa.Column("model", sa.String(500), nullable=False),
    sa.Column("artifact_id", sa.Integer()),
    sa.Column("loaded", sa.Boolean(), nullable=False),
    sa.Column("busy", sa.Boolean(), nullable=False),
    sa.Column("scoped", sa.Boolean(), nullable=False, default=False),
    sa.Column("front_door", sa.String(60)),
    sa.Column("backend", sa.String(120)),
    sa.Column("resident", sa.Boolean()),
    sa.Column("seen", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.Index("ix_engine_state_agent_id", "agent_id"),
)
sa.Table(
    "found_model", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("tier_id", sa.Integer(), nullable=False),
    sa.Column("path", sa.String(500), nullable=False),
    sa.Column("key", sa.String(40), nullable=False),
    sa.Column("layout", sa.String(20), nullable=False),
    sa.Column("format", sa.String(20), nullable=False),
    sa.Column("quantization", sa.String(40)),
    sa.Column("repo", sa.String(200)),
    sa.Column("revision", sa.String(64)),
    sa.Column("files", sa.JSON(), nullable=False),
    sa.Column("extras", sa.JSON(), nullable=False),
    sa.Column("hint", sa.JSON()),
    sa.Column("total_bytes", sa.BigInteger(), nullable=False),
    sa.Column("state", sa.String(20), nullable=False),
    sa.Column("candidates", sa.JSON()),
    sa.Column("artifact_id", sa.Integer()),
    sa.Column("created", sa.DateTime(timezone=True), nullable=False),
    sa.Column("hashes", sa.JSON()),
    sa.Column("hash_check", sa.JSON()),
    sa.Column("import_error", sa.String(500)),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.ForeignKeyConstraint(["tier_id"], ["tier.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("tier_id", "path", "key"),
)
sa.Table(
    "move_request", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("tier_id", sa.Integer(), nullable=False),
    sa.Column("source", sa.String(20), nullable=False),
    sa.Column("members", sa.JSON()),
    sa.Column("assign", sa.Boolean(), nullable=False),
    sa.Column("remove_hotter", sa.Boolean(), nullable=False),
    sa.Column("off_serving", sa.Boolean()),
    sa.Column("state", sa.String(20), nullable=False),
    sa.Column("note", sa.String(300)),
    sa.Column("detail", sa.String(300)),
    sa.Column("created", sa.DateTime(timezone=True), nullable=False),
    sa.Column("finished", sa.DateTime(timezone=True)),
    sa.Column("agent_id", sa.Integer()),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.ForeignKeyConstraint(["tier_id"], ["tier.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.Index("ix_move_request_artifact_id", "artifact_id"),
)
sa.Table(
    "revision_event", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("became_current", sa.DateTime(timezone=True)),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"], ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("id"),
    sa.Index("ix_revision_event_artifact_id", "artifact_id"),
)
sa.Table(
    "transfer_job", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("op", sa.String(10), nullable=False),
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("tier_id", sa.Integer(), nullable=False),
    sa.Column("source_tier_id", sa.Integer()),
    sa.Column("state", sa.Enum("proposed", "queued", "running", "cancelling", "done", "failed",
              "cancelled", name="jobstate"), nullable=False),
    sa.Column("rule", sa.String(40), nullable=False),
    sa.Column("reason", sa.String(300), nullable=False),
    sa.Column("detail", sa.String(500)),
    sa.Column("bytes_total", sa.BigInteger(), nullable=False),
    sa.Column("bytes_done", sa.BigInteger(), nullable=False),
    sa.Column("attempts", sa.Integer(), nullable=False),
    sa.Column("created", sa.DateTime(timezone=True), nullable=False),
    sa.Column("started", sa.DateTime(timezone=True)),
    sa.Column("finished", sa.DateTime(timezone=True)),
    sa.Column("agent_id", sa.Integer()),
    sa.Column("claim_id", sa.String(16)),
    sa.Column("lease_until", sa.DateTime(timezone=True)),
    sa.Column("not_before", sa.DateTime(timezone=True)),
    sa.Column("releases", sa.Integer()),
    sa.Column("wait_reason", sa.String(300)),
    sa.Column("staging", sa.String(200)),
    sa.Column("untouched", sa.Boolean()),
    sa.Column("revision", sa.String(64)),
    sa.Column("wrote_entry", sa.Boolean()),
    sa.ForeignKeyConstraint(["agent_id"], ["agent.id"]),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.ForeignKeyConstraint(["source_tier_id"], ["tier.id"]),
    sa.ForeignKeyConstraint(["tier_id"], ["tier.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.Index("ix_transfer_job_artifact_id", "artifact_id"),
)
sa.Table(
    "usage_event", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("engine", sa.String(40), nullable=False),
    sa.Column("at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.Index("ix_usage_event_artifact_id", "artifact_id"),
)
sa.Table(
    "usage_hour", first,
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("artifact_id", sa.Integer(), nullable=False),
    sa.Column("engine", sa.String(60), nullable=False),
    sa.Column("agent", sa.String(60), nullable=False),
    sa.Column("hour", sa.DateTime(timezone=True), nullable=False),
    sa.Column("requests", sa.Integer(), nullable=False),
    sa.Column("tests", sa.Integer(), nullable=False, default=0),
    sa.Column("tokens_in", sa.BigInteger(), nullable=False),
    sa.Column("tokens_out", sa.BigInteger(), nullable=False),
    sa.Column("seconds_loaded", sa.Integer(), nullable=False),
    sa.Column("estimated", sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(["artifact_id"], ["artifact.id"]),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("artifact_id", "engine", "agent", "hour"),
    sa.Index("ix_usage_hour_artifact_id", "artifact_id"),
    sa.Index("ix_usage_hour_hour", "hour"),
)


def upgrade() -> None:
    conn = op.get_bind()
    there = set(sa.inspect(conn).get_table_names())
    old = [t for t in first.sorted_tables if t.name in there]
    if "copy" in there and "tier_id" not in {
            c["name"] for c in sa.inspect(conn).get_columns("copy")}:
        raise SchemaError(
            "this database was made by one of the first two builds of 2026-12-10, which kept no "
            "tiers, so no later build can tell where its copies are. Nothing in it was changed. "
            "Move it aside, start with a new database, and scan the tiers for your models")
    first.create_all(conn)   # every table that is not there, with its enum types
    if old:
        log.info("taking over a database from before schema versions")
        (_take_over_sqlite if conn.dialect.name == "sqlite" else _take_over_postgresql)(conn, old)


def _shape(conn: sa.Connection, table: str) -> tuple:
    """What a table is, for comparing two of them."""
    i = sa.inspect(conn)
    return (
        {c["name"]: (str(c["type"]), c["nullable"], c["default"]) for c in i.get_columns(table)},
        {(*f["constrained_columns"], f["referred_table"], str(f["options"]))
         for f in i.get_foreign_keys(table)},
        {tuple(u["column_names"]) for u in i.get_unique_constraints(table)},
        {(x["name"], tuple(x["column_names"]), bool(x["unique"])) for x in i.get_indexes(table)},
        {(c["name"], c["sqltext"]) for c in i.get_check_constraints(table)})


def _filled(column: sa.Column) -> str:
    """What the rows that were there get for a column that is new to them, as SQL."""
    if column.default is not None:
        return str(sa.literal(column.default.arg, column.type).compile(
            dialect=op.get_bind().dialect, compile_kwargs={"literal_binds": True}))
    if not column.nullable:   # no build that this can meet lacks such a column
        raise SchemaError(f"the database lacks the column {column.table.name}."
                          f"{column.name}, which cannot be filled in. Nothing was changed")
    return "NULL"


def _take_over_sqlite(conn: sa.Connection, old: list[sa.Table]) -> None:
    """SQLite cannot add a constraint to a table, so one that differs is made again and its
    rows are copied over. Foreign keys are off (schema.exclusive). A column that is in no
    table here keeps its values, and may be left empty from now on."""
    q = conn.dialect.identifier_preparer.quote
    with sa.create_engine("sqlite://").connect() as new:
        first.create_all(new)
        differ = [t for t in old if _shape(conn, t.name) != _shape(new, t.name)]
    conn.exec_driver_sql("PRAGMA legacy_alter_table = ON")   # a rename changes no other table
    for table in differ:
        name, was = q(table.name), q(f"_old_{table.name}")
        have = {c["name"]: c["type"] for c in sa.inspect(conn).get_columns(table.name)}
        for index in sa.inspect(conn).get_indexes(table.name):
            conn.exec_driver_sql(f"DROP INDEX {q(index['name'])}")   # the new table takes its name
        conn.exec_driver_sql(f"ALTER TABLE {name} RENAME TO {was}")
        table.create(conn)
        values = {c.name: q(c.name) if c.name in have else _filled(c) for c in table.columns}
        for column in [c for c in values if c not in have]:
            log.info("column %s.%s added", table.name, column)
        for column in [c for c in have if c not in values]:
            conn.exec_driver_sql(f"ALTER TABLE {name} ADD COLUMN {q(column)} {have[column]}")
            values[column] = q(column)
        conn.exec_driver_sql(f"INSERT INTO {name} ({', '.join(map(q, values))}) "
                             f"SELECT {', '.join(values.values())} FROM {was}")
        conn.exec_driver_sql(f"DROP TABLE {was}")
    conn.exec_driver_sql("PRAGMA legacy_alter_table = OFF")


def _take_over_postgresql(conn: sa.Connection, old: list[sa.Table]) -> None:
    q = conn.dialect.identifier_preparer.quote
    for kind in {c.type for t in old for c in t.columns if isinstance(c.type, sa.Enum)}:
        for value in kind.enums:
            conn.exec_driver_sql(f"ALTER TYPE {kind.name} ADD VALUE IF NOT EXISTS '{value}'")
    for table in old:
        alter = f"ALTER TABLE {q(table.name)}"
        have = {c["name"]: c for c in sa.inspect(conn).get_columns(table.name)}
        for c in table.columns:
            if c.name not in have:
                conn.exec_driver_sql(
                    f"{alter} ADD COLUMN {q(c.name)} {c.type.compile(dialect=conn.dialect)} "
                    f"DEFAULT {_filled(c)}{'' if c.nullable else ' NOT NULL'}")
                log.info("column %s.%s added", table.name, c.name)
            if c.name not in have or (have[c.name]["default"] and not c.primary_key):
                conn.exec_driver_sql(f"{alter} ALTER COLUMN {q(c.name)} DROP DEFAULT")
        for name, c in have.items():
            if name not in table.columns and not c["nullable"]:
                conn.exec_driver_sql(f"{alter} ALTER COLUMN {q(name)} DROP NOT NULL")
        keys = {tuple(f["constrained_columns"])
                for f in sa.inspect(conn).get_foreign_keys(table.name)}
        for fk in table.foreign_key_constraints:
            if tuple(fk.column_keys) not in keys:
                _add_foreign_key(conn, table, fk)


def _add_foreign_key(conn: sa.Connection, table: sa.Table, fk: sa.ForeignKeyConstraint) -> None:
    """Rows that already refer to a missing row stay as they are, and the key then holds for
    every row written from now on."""
    q = conn.dialect.identifier_preparer.quote
    [column], [target] = list(fk.columns), [e.column for e in fk.elements]
    broken = conn.scalar(sa.select(sa.func.count()).select_from(table).where(
        column.is_not(None), column.not_in(sa.select(target))))
    if broken:
        log.warning("%d row(s) of %s have a %s that does not exist; nothing was changed in "
                    "them", broken, table.name, column.name)
    conn.exec_driver_sql(
        f"ALTER TABLE {q(table.name)} ADD FOREIGN KEY ({q(column.name)}) "
        f"REFERENCES {q(target.table.name)} ({q(target.name)}){' NOT VALID' if broken else ''}")
