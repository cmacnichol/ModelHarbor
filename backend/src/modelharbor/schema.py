"""The schema's version, and bringing a database to this build's (docs/architecture.md,
"Schema version").

The versions are the Alembic migrations in `migrations/versions/`, numbered in one line. The
database keeps the number of the last one it got in the table `schema_version`; a database
without that table was made by a build from before versions, or is new, and the first
migration handles both.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, MetaData, create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

log = logging.getLogger("modelharbor.db")

MIGRATIONS = Path(__file__).resolve().parent / "migrations"
VERSIONS = [MIGRATIONS / "versions"]
VERSION_TABLE = "schema_version"
WAIT_S = 60          # for another process that is starting on the same database
_LOCK = 1296582468   # any fixed number: ours among PostgreSQL's advisory locks


class SchemaError(SystemExit):
    """Why this build does not start on the database, which is as it was. SystemExit prints the
    message."""

    def __init__(self, why: str):
        super().__init__(f"modelharbor: {why}")


def config(connection: Connection | None = None, target: MetaData | None = None) -> Config:
    """Alembic's configuration, without an alembic.ini. `target`: the models' metadata, only
    for writing a new migration (scripts/new_migration.py)."""
    cfg = Config()
    cfg.set_main_option("script_location", MIGRATIONS.as_posix().replace("%", "%%"))
    cfg.set_main_option("path_separator", "newline")
    cfg.set_main_option("version_locations",
                        "\n".join(v.as_posix() for v in VERSIONS).replace("%", "%%"))
    cfg.set_main_option("file_template", "%%(rev)s_%%(slug)s")
    cfg.attributes.update(connection=connection, target=target)
    return cfg


def versions() -> list[str]:
    """Every version this build knows, oldest first."""
    scripts = ScriptDirectory.from_config(config())
    return [s.revision for s in scripts.walk_revisions()][::-1]


def version(conn: Connection) -> str | None:
    """The database's version, or None: a new one, or one from before versions."""
    if not inspect(conn).has_table(VERSION_TABLE):
        return None
    return conn.execute(text(f"SELECT version_num FROM {VERSION_TABLE}")).scalar_one_or_none()


def newer(at: str, known: list[str]) -> str:
    """Why this build does not use a database at a version it does not know."""
    return (f"the database has schema version {at}, and this build knows versions up to "
            f"{known[-1]}: a newer build of ModelHarbor has used it. Start that build or a "
            "later one, or restore the backup from before the upgrade "
            "(docs/guides/backup.md, \"Go back to the build before an upgrade\")")


@contextmanager
def exclusive(engine: Engine, *, foreign_keys: bool = True) -> Iterator[Connection]:
    """One transaction that only one process at a time is in: another that starts on the same
    database waits here, and then sees what this one did. An error rolls all of it back,
    changes to tables included.

    SQLite: a connection of its own, because Python's driver leaves DDL outside a transaction
    unless it is told to begin one, and foreign keys (`foreign_keys` off: a migration that
    makes a table again drops the old one) can only be switched outside a transaction."""
    if engine.dialect.name != "sqlite":
        with engine.begin() as conn:
            conn.execute(text(f"SET LOCAL lock_timeout = '{WAIT_S}s'"))
            try:
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(:ours, hashtext(current_schema()))"),
                    {"ours": _LOCK})
            except OperationalError as e:
                raise _in_use(engine, e) from e
            yield conn
        return
    own = create_engine(engine.url, poolclass=NullPool,
                        connect_args={"check_same_thread": False, "timeout": WAIT_S})

    @event.listens_for(own, "connect")
    def _connect(dbapi_conn, _record) -> None:
        dbapi_conn.isolation_level = None   # the driver begins and commits nothing by itself
        dbapi_conn.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")

    @event.listens_for(own, "begin")
    def _begin(conn: Connection) -> None:
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError as e:
            raise _in_use(engine, e) from e

    with own.begin() as conn:
        yield conn


def _in_use(engine: Engine, e: OperationalError) -> SchemaError:
    return SchemaError(f"the database {engine.url.database} is in use by another process, which "
                       f"did not let go of it for {WAIT_S} seconds. Stop the other ModelHarbor "
                       f"and start again ({str(e.orig).splitlines()[0]})")


def upgrade(engine: Engine) -> None:
    """Bring the database to this build's version: a new one gets every table, an older one
    the migrations it lacks, all in one transaction. Raises SchemaError, with the database as
    it was, when a migration fails or a newer build has used the database."""
    with exclusive(engine, foreign_keys=False) as conn:
        migrate(conn)


def migrate(conn: Connection) -> None:
    """`upgrade`, in the caller's transaction."""
    known, at = versions(), version(conn)
    if at == known[-1]:
        return
    if at is not None and at not in known:
        raise SchemaError(newer(at, known))
    try:
        if at is None and inspect(conn).get_table_names():
            # One from before versions. Its broken references are counted after this, which adds
            # foreign keys it lacked: rows that were broken all along are reported at every start
            # (db.check_foreign_keys).
            command.upgrade(config(conn), known[0])
        broken = _broken_references(conn)
        command.upgrade(config(conn), "head")
    except Exception as e:
        # The first line of a database error is the error; the statement follows.
        why = str(e).splitlines()[0] if str(e) else type(e).__name__
        raise SchemaError(
            f"the database could not be upgraded from schema version {at or 'none'} to "
            f"{known[-1]}, and nothing in it was changed: {why}. The build that used it before "
            "still runs on it") from e
    if more := _broken_references(conn) - broken:
        raise SchemaError(
            f"the upgrade to schema version {known[-1]} would leave rows that refer to missing "
            f"rows, in {', '.join(sorted({t for t, _, _ in more}))}, so nothing was changed")
    log.info("the database is at schema version %s%s", known[-1], f" (it was {at})" if at else "")


def _broken_references(conn: Connection) -> set[tuple]:
    """Rows that refer to a missing row. PostgreSQL has none: it checks every write."""
    if conn.dialect.name != "sqlite":
        return set()
    return {tuple(r[:3]) for r in conn.exec_driver_sql("PRAGMA foreign_key_check")}
