"""Database engine and session helpers."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from modelharbor import schema


class Base(DeclarativeBase):
    pass


log = logging.getLogger("modelharbor.db")

_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None
# Rows that refer to a row that does not exist, as the foreign-key check found them at the
# last start; shown in the health output. Only an SQLite database written while foreign keys
# were not enforced can have any.
foreign_key_violations = 0


def engine_url(url: str) -> str:
    """`url` with the PostgreSQL driver this package uses (psycopg 3) when it names none."""
    parsed = make_url(url)
    if parsed.drivername == "postgresql":
        parsed = parsed.set(drivername="postgresql+psycopg")
    return parsed.render_as_string(hide_password=False)


def make_engine(url: str) -> Engine:
    """An engine for `url`. SQLite enforces foreign keys on every connection, as PostgreSQL
    always does. A PostgreSQL password comes from the environment (PGPASSWORD, read by the
    driver) or a URL given in the environment, never from a config file."""
    url = engine_url(url)
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False})
        event.listen(engine, "connect", _sqlite_foreign_keys_on)
        return engine
    try:
        return create_engine(url, pool_pre_ping=True)
    except ModuleNotFoundError as e:
        raise RuntimeError(f"the database driver for {make_url(url).drivername} is not "
                           "installed; install ModelHarbor with the postgres extra "
                           "(modelharbor[postgres])") from e


def _sqlite_foreign_keys_on(dbapi_conn, _record) -> None:
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.close()


def check_foreign_keys(engine: Engine) -> int:
    """Log each row that refers to a row that does not exist, and return how many. Rows are
    never deleted or changed here, and the service starts whatever the count. PostgreSQL
    enforces foreign keys at every write, so only SQLite is checked."""
    if engine.dialect.name != "sqlite":
        return 0
    with engine.connect() as conn:
        rows = conn.execute(text("PRAGMA foreign_key_check")).all()
    for table, rowid, parent, _ in rows:
        log.warning("%s row %s refers to a row of %s that does not exist; nothing was "
                    "changed, fix or remove the row by hand", table, rowid, parent)
    if rows:
        log.warning("the foreign-key check found %d row(s) that refer to missing rows",
                    len(rows))
    return len(rows)


def init_db(url: str) -> Engine:
    """Open the database and bring it up to date: its tables (modelharbor/schema.py), then the
    values an older version wrote (tiers/upgrade.py)."""
    global _engine, _SessionLocal, foreign_key_violations
    from modelharbor.catalog import follow, models  # noqa: F401  (tables; dependency rule)
    from modelharbor.tiers import upgrade

    if _engine is not None:
        _engine.dispose()   # a second start in one process (tests) releases the old pool
    _engine = make_engine(url)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    schema.upgrade(_engine)
    foreign_key_violations = check_foreign_keys(_engine)
    with starting() as session:   # a database written before the rule existed
        changed = follow.follow_dependents(session)
        upgrade.run(session)
    for alias in changed:
        log.info("%s is a dependency: its tier now follows the models that use it", alias)
    return _engine


@contextmanager
def starting() -> Iterator[Session]:
    """A session for what a start writes: another process that starts at the same moment waits
    until it is done. It is one transaction, whatever is committed in it."""
    if _engine is None:
        raise RuntimeError("init_db() has not been called")
    with schema.exclusive(_engine) as conn, Session(bind=conn, expire_on_commit=False,
                                                    join_transaction_mode="rollback_only") as s:
        yield s
        s.commit()


def health() -> dict:
    """For the health output: the database kind, and the rows that referred to missing rows
    at the last start (each is logged); a count above zero does not make the service
    unhealthy."""
    return {"dialect": _engine.dialect.name if _engine is not None else None,
            "foreign_key_violations": foreign_key_violations}


def new_session() -> Session:
    """A session for code outside a request; use it as a context manager."""
    if _SessionLocal is None:
        raise RuntimeError("init_db() has not been called")
    return _SessionLocal()


def get_session() -> Iterator[Session]:
    with new_session() as session:
        yield session
