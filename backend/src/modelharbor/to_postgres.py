"""`modelharbor-to-postgres`: copy the service's SQLite database into an empty PostgreSQL one
(docs/guides/backup.md, "From SQLite to PostgreSQL").

Run by hand, once, with the service stopped. The SQLite file is only read. Everything written
is one transaction: a row PostgreSQL refuses, or a table whose row counts differ, leaves the
target as empty as it was.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Connection,
    Table,
    Text,
    create_engine,
    func,
    insert,
    inspect,
    null,
    select,
    type_coerce,
)
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError

from modelharbor import schema
from modelharbor.catalog import models  # noqa: F401  (declares the tables)
from modelharbor.config import load_settings
from modelharbor.db import Base, engine_url, make_engine


class CopyRefused(Exception):
    """Why nothing was copied, for the person who ran the command."""


def open_source(path: Path) -> Engine:
    """The SQLite file, read-only: nothing in it changes, and a mistyped path is an error
    instead of a new, empty database."""
    if not path.is_file():
        raise CopyRefused(f"there is no file {path}")
    uri = f"{path.resolve().as_uri()}?mode=ro"
    return create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))


def _count(conn: Connection, table: str) -> int:
    quoted = conn.dialect.identifier_preparer.quote(table)
    return conn.exec_driver_sql(f"SELECT count(*) FROM {quoted}").scalar_one()


def _check_source(conn: Connection, tables: list[Table]) -> None:
    """Refuse a file that is not at this build's schema version, that has not every table and
    column of it, or that has rows in a table this version does not know: none could be copied
    whole."""
    known_versions, at = schema.versions(), schema.version(conn)
    if at is not None and at not in known_versions:
        raise CopyRefused(schema.newer(at, known_versions))
    inspector = inspect(conn)
    present = {name: {c["name"] for c in inspector.get_columns(name)}
               for name in inspector.get_table_names()}
    lacking = [t.name if t.name not in present else f"{t.name}.{c.name}"
               for t in tables for c in t.columns if c.name not in present.get(t.name, ())]
    if lacking or at != known_versions[-1]:
        what = (f"lacks {', '.join(dict.fromkeys(lacking))}" if lacking else
                f"has schema version {at or 'none'} and this version needs {known_versions[-1]}")
        raise CopyRefused(
            f"the file {what}: an older version of ModelHarbor wrote it. Start this version of "
            "the service on it once, stop the service, and run this command again")
    known = {t.name: set(t.columns.keys()) for t in tables}
    present.pop(schema.VERSION_TABLE)   # the target gets its own
    for name, columns in present.items():
        quote = conn.dialect.identifier_preparer.quote
        if name not in known:
            if n := _count(conn, name):
                raise CopyRefused(f"the table {name} holds {n} row(s) and this version does "
                                  "not know it, so they would be left behind")
            continue
        for column in sorted(columns - known[name]):
            # Startup drops no column, so an older database can have some nothing reads.
            if conn.exec_driver_sql(f"SELECT count({quote(column)}) FROM {quote(name)}").scalar():
                print(f"not copied, this version does not use it: the column {name}.{column}")


def _parents_first(table: Table, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` with each one after the rows of its own table it refers to: an artifact after
    the one that superseded it. PostgreSQL checks a foreign key at every insert."""
    own = [(fk.parent.name, fk.column.name) for fk in table.foreign_keys
           if fk.column.table is table]
    out: list[dict[str, Any]] = []
    there: set[tuple[str, Any]] = set()
    while rows and own:
        ready, wait = [], []
        for r in rows:
            placed = all(r[child] is None or (parent, r[child]) in there
                         for child, parent in own)
            (ready if placed else wait).append(r)
        if not ready:
            raise CopyRefused(f"{table.name}: rows that refer to a row that does not exist, or "
                              f"to each other: {', '.join(_key(table, r) for r in wait)}")
        there |= {(parent, r[parent]) for r in ready for _, parent in own}
        out, rows = out + ready, wait
    return out + rows


def _key(table: Table, row: dict[str, Any]) -> str:
    return " ".join(f"{c.name} {row[c.name]}" for c in table.primary_key)


def _copy_table(source: Connection, target: Connection, table: Table) -> None:
    # JSON columns are read as text, because NULL (not known yet) and JSON null both read as
    # None otherwise, and queries tell them apart.
    raw = {c.name for c in table.columns if isinstance(c.type, JSON)}
    rows = [dict(r) for r in source.execute(select(*(
        type_coerce(c, Text).label(c.name) if c.name in raw else c for c in table.columns
    )).order_by(*table.primary_key)).mappings()]
    # One by one, which is slower, so that a refused row can be named.
    for row in _parents_first(table, rows):
        values = {name: v if name not in raw else null() if v is None else json.loads(v)
                  for name, v in row.items()}
        try:
            target.execute(insert(table).values(values))
        except DBAPIError as e:
            raise CopyRefused(f"{table.name} ({_key(table, row)}): "
                              f"{str(e.orig).splitlines()[0]}") from e


def _set_sequences(conn: Connection, tables: list[Table]) -> None:
    """PostgreSQL takes a new row's id from a sequence, which a row inserted with its id does
    not advance. An empty table's stays at its start: setval ignores NULL."""
    if conn.dialect.name != "postgresql":
        return
    quote = conn.dialect.identifier_preparer
    for table in tables:
        column = table.autoincrement_column
        if column is not None:
            conn.execute(select(func.setval(
                func.pg_get_serial_sequence(quote.format_table(table), column.name),
                select(func.max(column)).scalar_subquery())))


def copy_database(source: Engine, target: Engine) -> list[tuple[str, int, int]]:
    """Copy every row of every table, and return (table, rows in the source, rows in the
    target) as counted at the end. Raises CopyRefused, with nothing kept in the target."""
    tables = Base.metadata.sorted_tables   # a table after the ones it refers to
    with source.connect() as src, target.begin() as dst:
        src.exec_driver_sql("BEGIN")   # one read transaction: all of it as of one moment
        if there := inspect(dst).get_table_names():
            raise CopyRefused("the target database is not empty: it has the table(s) "
                              f"{', '.join(sorted(there))}. Give an empty database")
        _check_source(src, tables)
        schema.migrate(dst)
        for table in tables:
            _copy_table(src, dst, table)
        _set_sequences(dst, tables)
        counts = [(t.name, _count(src, t.name), _count(dst, t.name)) for t in tables]
        if differ := [f"{name} ({a} and {b})" for name, a, b in counts if a != b]:
            raise CopyRefused(f"the row counts differ: {', '.join(differ)}")
    return counts


def build_parser() -> argparse.ArgumentParser:
    """The command's grammar (also read by scripts/gen_reference.py for docs/reference)."""
    p = argparse.ArgumentParser(
        prog="modelharbor-to-postgres",
        description="Copy the service's SQLite database into an empty PostgreSQL database, "
                    "and compare the row counts of every table. Stop the service first.",
        epilog="The target is the database the service is set to use: MODELHARBOR_DATABASE_URL, "
               "or database_url in harbor.yml. Its password comes from the environment only "
               "(PGPASSWORD). The SQLite file is only read; when anything is refused, the "
               "target stays empty and the exit code is 1.")
    p.add_argument("sqlite_file", type=Path,
                   help="the SQLite database to copy: data/modelharbor.db under the service's "
                        "home folder, unless its configuration named another")
    return p


def main() -> None:
    a = build_parser().parse_args()
    url = make_url(engine_url(load_settings().database_url))
    if url.get_backend_name() != "postgresql":
        sys.exit("modelharbor-to-postgres: the service is not set to use PostgreSQL. Set "
                 "MODELHARBOR_DATABASE_URL, or database_url in harbor.yml, to "
                 "postgresql://<user>@<host>:5432/<database>")
    try:
        counts = copy_database(open_source(a.sqlite_file),
                               make_engine(url.render_as_string(hide_password=False)))
    except (CopyRefused, RuntimeError) as e:
        sys.exit(f"modelharbor-to-postgres: nothing was copied: {e}")
    except DBAPIError as e:   # no connection, or a file that is not a database
        sys.exit(f"modelharbor-to-postgres: nothing was copied: {e.orig}")
    width = max(len(name) for name, _, _ in counts)
    print(f"{'table':{width}}  {'SQLite':>10}  {'PostgreSQL':>10}")
    for name, before, after in counts:
        print(f"{name:{width}}  {before:>10}  {after:>10}")
    print(f"copied {sum(n for _, _, n in counts)} row(s) in {len(counts)} tables to "
          f"{url.render_as_string(hide_password=True)}")


if __name__ == "__main__":
    main()
