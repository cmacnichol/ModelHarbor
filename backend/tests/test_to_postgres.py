"""`modelharbor-to-postgres` (issue 342): every row of every table reaches the new database.

The copy itself runs on both databases, so its rules are tested without PostgreSQL too; what
only PostgreSQL has (sequences, enforced lengths, a rolled back CREATE TABLE) is tested when
the suite runs on it (tests/databases.py).
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import sys

import pytest
from databases import database_url, on_postgresql
from fastapi.testclient import TestClient
from sqlalchemy import (
    JSON,
    Boolean,
    Enum,
    Float,
    Integer,
    String,
    func,
    insert,
    inspect,
    null,
    select,
)

from modelharbor import to_postgres
from modelharbor.app import create_app
from modelharbor.catalog.models import Artifact, UTCDateTime
from modelharbor.config import Settings
from modelharbor.db import Base, make_engine, new_session
from modelharbor.to_postgres import CopyRefused, copy_database, open_source

TABLES = Base.metadata.sorted_tables
postgresql_only = pytest.mark.skipif(not on_postgresql(), reason="only PostgreSQL does this")


def value(column, n: int):
    """A made-up value for row `n`, as long as the column takes, not plain ASCII."""
    kind = column.type
    if isinstance(kind, Enum):
        return kind.enums[n % len(kind.enums)]
    if isinstance(kind, UTCDateTime):
        return dt.datetime(2026, 12, 25, 10, 11, 12, 345678, tzinfo=dt.UTC) + dt.timedelta(days=n)
    if isinstance(kind, JSON):
        return {"n": n, "text": "é\"\\\n", "list": [1.5, None, True]}
    if isinstance(kind, Boolean):
        return n % 2 == 0
    if isinstance(kind, Float):
        return n + 0.1
    if isinstance(kind, Integer):   # BigInteger is one too
        return n if type(kind) is Integer else 2**40 + n
    text = f"{n}é"
    return text.ljust(kind.length, "x") if isinstance(kind, String) and kind.length else text


@pytest.fixture
def sqlite_file(tmp_path):
    """A database the service made, with three rows in every table: one with every column
    set, one with each nullable column NULL, and one with JSON null where JSON may be. A new
    table or column is covered without a change here."""
    path = tmp_path / "home" / "modelharbor.db"
    path.parent.mkdir()
    url = f"sqlite:///{path.as_posix()}"
    create_app(Settings(database_url=url))
    engine = make_engine(url)
    with engine.begin() as conn:
        for table in reversed(TABLES):
            conn.execute(table.delete())
        for table in TABLES:
            for n in (1, 2, 3):
                row = {}
                for c in table.columns:
                    if c.foreign_keys:
                        # An artifact is superseded by a later one: 1 by 2, 2 by 3.
                        own = any(fk.column.table is table for fk in c.foreign_keys)
                        row[c.name] = (n + 1 if n < 3 else None) if own else n
                    elif c.primary_key and isinstance(c.type, Integer):
                        row[c.name] = n
                    elif c.nullable and n == 2:
                        row[c.name] = null()
                    elif isinstance(c.type, JSON) and c.nullable and n == 3:
                        row[c.name] = JSON.NULL
                    else:
                        row[c.name] = value(c, n)
                if table.name == "artifact":
                    row["alias"] = "chat-small"   # three revisions of one alias
                    conn.exec_driver_sql("PRAGMA defer_foreign_keys = ON")
                if table.name == "tier":
                    row["root"] = ""   # as startup leaves it, which splits any other value
                conn.execute(insert(table).values(row))
    engine.dispose()
    return path


@pytest.fixture
def target(tmp_path):
    engine = make_engine(database_url(tmp_path, "target"))
    yield engine
    engine.dispose()


def contents(engine) -> dict[str, list]:
    """Every value of every row, and whether it is NULL (JSON null reads as None as well)."""
    with engine.connect() as conn:
        return {t.name: sorted(
            (tuple(r) for r in conn.execute(
                select(*t.columns, *(c.is_(None) for c in t.columns)))), key=repr)
            for t in TABLES}


def tables_in(engine) -> list[str]:
    with engine.connect() as conn:
        return inspect(conn).get_table_names()


def test_every_row_and_value_is_copied(sqlite_file, target):
    before = sqlite_file.read_bytes()
    source = open_source(sqlite_file)

    counts = copy_database(source, target)

    assert counts == [(t.name, 3, 3) for t in TABLES]
    assert contents(target) == contents(source)
    source.dispose()
    assert sqlite_file.read_bytes() == before


def test_the_service_starts_on_the_copy_and_gives_new_rows_new_ids(sqlite_file, target,
                                                                   tmp_path):
    """On PostgreSQL an id comes from a sequence, which rows copied with their id leave at 1."""
    source = open_source(sqlite_file)
    copy_database(source, target)
    source.dispose()

    client = TestClient(create_app(Settings(database_url=database_url(tmp_path, "target"))))
    assert client.get("/api/health").json()["database"]["foreign_key_violations"] == 0
    with new_session() as session:
        for table in TABLES:
            if table.autoincrement_column is None:
                continue
            row = {c.name: value(c, 4) if not c.foreign_keys else None if c.nullable else 1
                   for c in table.columns if not c.primary_key}
            if table.name in ("copy", "dependency"):   # one per pair: another pair
                row |= {"artifact_id": 1, "requires_id": 3, "tier_id": 3}
                row = {k: v for k, v in row.items() if k in table.columns}
            made = session.execute(insert(table).values(row)).inserted_primary_key[0]
            highest = session.scalar(select(func.max(table.autoincrement_column)))
            assert made == highest >= 4, table.name
        session.rollback()


def test_an_empty_table_starts_at_id_1(tmp_path, target):
    path = tmp_path / "empty.db"
    create_app(Settings(database_url=f"sqlite:///{path.as_posix()}"))
    source = open_source(path)
    copy_database(source, target)
    source.dispose()
    with target.begin() as conn:
        made = conn.execute(insert(Artifact.__table__).values(alias="a", repo="o/a",
                                                              format="mlx"))
        assert made.inserted_primary_key[0] == 1


def test_a_target_that_is_not_empty_is_refused(sqlite_file, target):
    with target.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE other (id INTEGER)")
    source = open_source(sqlite_file)
    with pytest.raises(CopyRefused, match="not empty.*other"):
        copy_database(source, target)
    source.dispose()
    assert tables_in(target) == ["other"]


def test_a_database_an_older_version_wrote_is_refused(sqlite_file, target):
    with sqlite3.connect(sqlite_file) as conn:
        conn.execute("ALTER TABLE artifact DROP COLUMN user_note")
        conn.execute("DROP TABLE usage_hour")
    conn.close()
    source = open_source(sqlite_file)
    with pytest.raises(CopyRefused, match=r"artifact\.user_note, usage_hour: an older"):
        copy_database(source, target)
    source.dispose()
    assert tables_in(target) == []


def test_rows_of_a_table_this_version_does_not_know_are_never_left_behind(sqlite_file, target):
    """The table `workload` of an older version (docs/architecture.md): empty, it is no loss."""
    with sqlite3.connect(sqlite_file) as conn:
        conn.execute("CREATE TABLE workload (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO workload (name) VALUES ('coding-default')")
        conn.commit()
        source = open_source(sqlite_file)
        with pytest.raises(CopyRefused, match="workload holds 1 row"):
            copy_database(source, target)
        conn.execute("DELETE FROM workload")
        conn.commit()
        assert len(copy_database(source, target)) == len(TABLES)
        source.dispose()
    conn.close()


def test_a_column_this_version_does_not_use_is_named(sqlite_file, target, capsys):
    with sqlite3.connect(sqlite_file) as conn:
        conn.execute("ALTER TABLE tier ADD COLUMN rank INTEGER")
        conn.execute("ALTER TABLE tier ADD COLUMN unused INTEGER")
        conn.execute("UPDATE tier SET rank = 1")
    conn.close()
    source = open_source(sqlite_file)
    copy_database(source, target)
    source.dispose()
    out = capsys.readouterr().out
    assert "tier.rank" in out and "tier.unused" not in out


def test_rows_that_refer_to_a_missing_row_of_their_own_table_are_refused(sqlite_file, target):
    with sqlite3.connect(sqlite_file) as conn:   # foreign keys are off on a plain connection
        conn.execute("UPDATE artifact SET superseded_by_id = 99 WHERE id = 2")
    conn.close()
    source = open_source(sqlite_file)
    with pytest.raises(CopyRefused, match="artifact: .*id 1, id 2"):
        copy_database(source, target)
    source.dispose()


@postgresql_only
@pytest.mark.parametrize(("change", "said"), [
    ("UPDATE copy SET tier_id = 99 WHERE id = 2", r"copy \(id 2\): .*foreign key"),
    ("UPDATE tier SET host = printf('%.*c', 101, 'x') WHERE id = 3",
     r"tier \(id 3\): value too long"),
])
def test_a_row_postgresql_refuses_is_named_and_the_target_stays_empty(sqlite_file, target,
                                                                      change, said):
    with sqlite3.connect(sqlite_file) as conn:
        conn.execute(change)
    conn.close()
    source = open_source(sqlite_file)
    with pytest.raises(CopyRefused, match=said):
        copy_database(source, target)
    source.dispose()
    assert tables_in(target) == []


def run(monkeypatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["modelharbor-to-postgres", *args])
    to_postgres.main()


def test_the_command_refuses_a_file_that_is_not_there(tmp_path, monkeypatch):
    monkeypatch.setenv("MODELHARBOR_DATABASE_URL", "postgresql://u@db.example.lan/mh")
    path = tmp_path / "no.db"
    with pytest.raises(SystemExit, match="there is no file"):
        run(monkeypatch, str(path))
    assert not path.exists()   # SQLite makes a missing file by default


def test_the_command_refuses_a_service_still_set_to_sqlite(sqlite_file, tmp_path, monkeypatch):
    monkeypatch.setenv("MODELHARBOR_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MODELHARBOR_CONFIG", raising=False)
    monkeypatch.delenv("MODELHARBOR_DATABASE_URL", raising=False)
    with pytest.raises(SystemExit, match="MODELHARBOR_DATABASE_URL"):
        run(monkeypatch, str(sqlite_file))


@postgresql_only
def test_the_command_prints_the_counts_and_no_password(sqlite_file, tmp_path, monkeypatch,
                                                       capsys):
    url = database_url(tmp_path, "target")
    monkeypatch.setenv("MODELHARBOR_DATABASE_URL", url)
    run(monkeypatch, str(sqlite_file))
    out = capsys.readouterr().out
    password = make_engine(url).url.password
    assert password and password not in out
    assert f"copied {3 * len(TABLES)} row(s) in {len(TABLES)} tables" in out
    # Run again by mistake: the second run changes nothing.
    with pytest.raises(SystemExit, match="not empty"):
        run(monkeypatch, str(sqlite_file))
