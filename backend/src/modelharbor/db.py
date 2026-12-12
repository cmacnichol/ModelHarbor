"""Database engine and session helpers."""

from __future__ import annotations

import logging
from collections.abc import Iterator

from sqlalchemy import Column, MetaData, create_engine, inspect, literal, text
from sqlalchemy.engine import Dialect, Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


log = logging.getLogger("modelharbor.db")

_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def init_db(url: str) -> Engine:
    global _engine, _SessionLocal
    from modelharbor.catalog import follow, models  # noqa: F401  (tables; dependency rule)

    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    _engine = create_engine(url, connect_args=connect_args)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    Base.metadata.create_all(_engine)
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


def new_session() -> Session:
    """A session for code outside a request; use it as a context manager."""
    if _SessionLocal is None:
        raise RuntimeError("init_db() has not been called")
    return _SessionLocal()


def get_session() -> Iterator[Session]:
    with new_session() as session:
        yield session
