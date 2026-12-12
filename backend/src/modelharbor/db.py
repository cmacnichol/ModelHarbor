"""Database engine and session helpers."""

from __future__ import annotations

import logging
from collections.abc import Iterator

from sqlalchemy import Column, MetaData, create_engine, event, inspect, literal, text
from sqlalchemy.engine import Dialect, Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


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
    global _engine, _SessionLocal, foreign_key_violations
    from modelharbor.catalog import follow, models  # noqa: F401  (tables; dependency rule)

    if _engine is not None:
        _engine.dispose()   # a second start in one process (tests) releases the old pool
    _engine = make_engine(url)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    Base.metadata.create_all(_engine)
    foreign_key_violations = check_foreign_keys(_engine)
    add_missing_columns(_engine, Base.metadata)
    from modelharbor.tiers import upgrade

    upgrade.add_enum_values(_engine)
    with _SessionLocal() as session:   # a database written before the rule existed
        changed = follow.follow_dependents(session)
        session.commit()
        upgrade.run(session)
    for alias in changed:
        log.info("%s is a dependency: its tier now follows the models that use it", alias)
    return _engine


def add_column_sql(column: Column, dialect: Dialect) -> str | None:
    """The statement that adds `column` to its table, or None when it cannot be added to a
    table that has rows: a column that is neither nullable nor has a default."""
    quote = dialect.identifier_preparer
    sql = (f"ALTER TABLE {quote.format_table(column.table)} ADD COLUMN "
           f"{quote.quote(column.name)} {column.type.compile(dialect=dialect)}")
    default = None
    if column.server_default is not None:
        arg = getattr(column.server_default, "arg", None)
        if arg is None:
            return None  # a computed or identity default: not something to add in place
        default = (str(literal(arg).compile(dialect=dialect,
                                            compile_kwargs={"literal_binds": True}))
                   if isinstance(arg, str) else
                   str(arg.compile(dialect=dialect, compile_kwargs={"literal_binds": True})))
    elif column.default is not None and column.default.is_scalar:
        default = str(literal(column.default.arg, column.type).compile(
            dialect=dialect, compile_kwargs={"literal_binds": True}))
    if default is not None:
        sql += f" DEFAULT {default}"
    if not column.nullable:
        if default is None:
            return None
        sql += " NOT NULL"
    return sql


def add_missing_columns(engine: Engine, metadata: MetaData) -> list[str]:
    """Add the columns `metadata` declares that an existing table lacks, so a database made
    by an older version works with this one. Returns what was added, as "table.column".

    Only ever adds a column that is nullable or has a default; existing rows read back
    empty, or with the default. Nothing is dropped, renamed or retyped, and no data is
    touched. A column that cannot be added is reported and left out (the service will fail
    where it uses that column). Constraints declared on a column (a foreign key, an index)
    are not created for a column added this way."""
    inspector = inspect(engine)
    present = set(inspector.get_table_names())
    added: list[str] = []
    for table in metadata.sorted_tables:
        if table.name not in present:
            continue  # create_all makes whole tables
        have = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in have:
                continue
            name = f"{table.name}.{column.name}"
            sql = add_column_sql(column, engine.dialect)
            if sql is None:
                log.error("the database lacks column %s, which is neither nullable nor has "
                          "a default, so it was not added; add it by hand or start from a "
                          "new database", name)
                continue
            with engine.begin() as conn:
                conn.execute(text(sql))
            log.info("added column %s", name)
            added.append(name)
    return added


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
