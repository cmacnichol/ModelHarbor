"""Which database the tests use (docs/adr/0002).

Without `MODELHARBOR_TEST_DATABASE_URL` every test gets a new SQLite file in its temporary
folder. With it (a PostgreSQL URL whose database name contains "test"), every database a
test asks for is a new schema in that database, dropped when the test ends.

Each pytest-xdist worker uses a database of its own next to the named one (`<name>_gw0`, ...),
made at its first use and kept for the next run: a test ends every other connection to its
database (`drop_test_databases`), which must not reach the tests of another worker.
"""

from __future__ import annotations

import os
import uuid
from functools import cache
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

ENV = "MODELHARBOR_TEST_DATABASE_URL"

_admin: Engine | None = None
_made: dict[tuple[str, str], tuple[str, str]] = {}   # (folder, name) -> (url, schema)


def server_url() -> str | None:
    """The test server's URL, or None to use SQLite. Refuses a database not named for tests,
    so a stray variable can never point the suite at a real database."""
    url = os.environ.get(ENV)
    if not url:
        return None
    parsed = make_url(url)
    if not parsed.get_backend_name().startswith("postgresql"):
        pytest.exit(f"{ENV} must be a PostgreSQL URL", returncode=2)
    if "test" not in (parsed.database or ""):
        pytest.exit(f"{ENV} must name a database whose name contains 'test'", returncode=2)
    if parsed.drivername == "postgresql":
        parsed = parsed.set(drivername="postgresql+psycopg")
    if worker := os.environ.get("PYTEST_XDIST_WORKER"):
        parsed = _worker_database(parsed, worker)
    return parsed.render_as_string(hide_password=False)


@cache
def _worker_database(named: URL, worker: str) -> URL:
    own = named.set(database=f"{named.database}_{worker}")
    engine = create_engine(named, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with engine.connect() as conn:
        if conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :own"),
                       {"own": own.database}) is None:
            conn.execute(text(f'CREATE DATABASE "{own.database}"'))
    return own


def on_postgresql() -> bool:
    return server_url() is not None


def database_url(folder: Path, name: str = "t") -> str:
    """A database for one test: the same URL for the same folder and name within a test."""
    base = server_url()
    if base is None:
        return f"sqlite:///{(folder / f'{name}.db').as_posix()}"
    key = (str(folder), name)
    if key not in _made:
        global _admin
        if _admin is None:
            _admin = create_engine(base, isolation_level="AUTOCOMMIT", pool_size=1)
        schema = f"t_{uuid.uuid4().hex[:16]}"
        with _admin.connect() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
        url = make_url(base).update_query_dict({"options": f"-csearch_path={schema}"})
        _made[key] = (url.render_as_string(hide_password=False), schema)
    return _made[key][0]


def forget_version(session: Session) -> None:
    """Make the database one from before schema versions, as every build until 2026-12-26 left
    it: the next start takes it over and gives it the columns the test dropped. The columns
    of later migrations go, since no such build had them."""
    session.execute(text("DROP TABLE schema_version"))
    session.execute(text("ALTER TABLE transfer_job DROP COLUMN retries"))
    session.execute(text("ALTER TABLE artifact DROP COLUMN context_length"))
    session.execute(text("ALTER TABLE artifact DROP COLUMN context_bytes_per_token"))
    session.execute(text("ALTER TABLE transfer_job DROP COLUMN bytes_kept"))
    session.execute(text("ALTER TABLE engine_status DROP COLUMN behind"))
    session.execute(text("ALTER TABLE agent DROP COLUMN front_door_roles"))
    session.execute(text("ALTER TABLE artifact DROP COLUMN update_others"))
    session.execute(text("ALTER TABLE artifact DROP COLUMN sound_needs"))
    session.execute(text("DROP TABLE gguf_header"))


def drop_test_databases() -> None:
    """End of a test: close the service's connections, forget what was compiled for them, and
    drop the schemas it made."""
    from modelharbor import db

    if db._engine is not None:
        db._engine.dispose()
    # SQLAlchemy keeps the statements it compiled per mapper and engine, and the PostgreSQL
    # dialect the queries it reads tables with. The next test has a new engine, so they would
    # only pile up (thousands of objects a test on PostgreSQL).
    for mapper in db.Base.registry.mappers:
        if compiled := mapper.__dict__.get("_compiled_cache"):
            compiled.clear()
    for kept in vars(PGDialect).values():
        if hasattr(kept, "cache_clear"):
            kept.cache_clear()
    if not _made:
        return
    assert _admin is not None
    with _admin.connect() as conn:
        # A session a test left open (harmless on SQLite) would hold locks the drop waits
        # for: end every other connection to the test database first.
        conn.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                          "WHERE datname = current_database() AND pid <> pg_backend_pid()"))
        for _, schema in _made.values():
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
    _made.clear()
