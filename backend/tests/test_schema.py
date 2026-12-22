"""Startup adds columns a newer version declares to a database an older version made."""

from __future__ import annotations

import logging

from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, inspect, text
from sqlalchemy.dialects import postgresql

from modelharbor.app import create_app
from modelharbor.db import add_column_sql, add_missing_columns, init_db, new_session


def _old_and_new(url: str):
    """A table as an older version made it (with one row), and as a newer one declares it."""
    engine = create_engine(url)
    old = MetaData()
    Table("thing", old, Column("id", Integer, primary_key=True), Column("name", String(20)))
    old.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO thing (id, name) VALUES (1, 'kept')"))
    new = MetaData()
    Table("thing", new,
          Column("id", Integer, primary_key=True),
          Column("name", String(20)),
          Column("remark", String(50)),                              # nullable
          Column("count", Integer, nullable=False, default=0),       # has a default
          Column("flag", Integer, nullable=False, server_default="1"),
          Column("must", String(10), nullable=False))                # neither: not added
    Table("fresh", new, Column("id", Integer, primary_key=True))     # a table, not a column
    return engine, new


def test_missing_columns_are_added_and_rows_kept(tmp_path, caplog):
    engine, new = _old_and_new(database_url(tmp_path, "old"))
    with caplog.at_level(logging.INFO, logger="modelharbor.db"):
        added = add_missing_columns(engine, new)
    assert added == ["thing.remark", "thing.count", "thing.flag"]
    assert {c["name"] for c in inspect(engine).get_columns("thing")} == {
        "id", "name", "remark", "count", "flag"}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT name, remark, count, flag FROM thing")).all() == [
            ("kept", None, 0, 1)]
    logged = [r.getMessage() for r in caplog.records]
    assert [m for m in logged if "added column" in m] == [
        "added column thing.remark", "added column thing.count", "added column thing.flag"]
    refused = [r for r in caplog.records if "thing.must" in r.getMessage()]
    assert len(refused) == 1 and refused[0].levelno == logging.ERROR
    assert "neither nullable nor has a default" in refused[0].getMessage()


def test_a_current_database_is_left_alone(tmp_path, caplog):
    engine, new = _old_and_new(database_url(tmp_path, "old"))
    add_missing_columns(engine, new)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="modelharbor.db"):
        assert add_missing_columns(engine, new) == []
    assert not [r for r in caplog.records if "added column" in r.getMessage()]


def test_the_statement_is_valid_for_postgresql():
    _, new = _old_and_new("sqlite://")
    cols = new.tables["thing"].c
    dialect = postgresql.dialect()
    assert add_column_sql(cols.remark, dialect) == \
        "ALTER TABLE thing ADD COLUMN remark VARCHAR(50)"
    assert add_column_sql(cols.count, dialect) == \
        "ALTER TABLE thing ADD COLUMN count INTEGER DEFAULT 0 NOT NULL"
    assert add_column_sql(cols.flag, dialect) == \
        "ALTER TABLE thing ADD COLUMN flag INTEGER DEFAULT '1' NOT NULL"
    assert add_column_sql(cols.must, dialect) is None


def test_the_service_starts_on_an_older_database_and_serves_the_new_column(settings):
    init_db(settings.database_url)
    client = TestClient(create_app(settings))
    client.post("/api/catalog/import/registry")
    with new_session() as session:   # as a version before notes and tags left it
        session.execute(text("ALTER TABLE artifact DROP COLUMN user_note"))
        session.execute(text("ALTER TABLE artifact DROP COLUMN tags"))
        session.commit()
        assert not {"user_note", "tags"} & {
            c["name"] for c in inspect(session.get_bind()).get_columns("artifact")}

    client = TestClient(create_app(settings))   # the service starts again
    arts = {a["alias"]: a for a in client.get("/api/catalog/artifacts").json()}
    assert set(arts) == {"big", "big-draft"} and arts["big"]["note"] is None
    assert arts["big"]["tags"] == []
    r = client.patch(f"/api/catalog/artifacts/{arts['big']['id']}",
                     json={"note": "fast", "tags": ["coding"]})
    assert r.status_code == 200 and r.json()["note"] == "fast"
    assert r.json()["tags"] == ["coding"]
