"""The schema's versions (docs/architecture.md, "Schema version"): the migrations make the
tables the models declare, take over a database of any earlier build with every row kept, and
change nothing when they cannot finish. Every test runs on PostgreSQL too (tests/databases.py).
"""

from __future__ import annotations

import datetime as dt
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command
from databases import database_url, forget_version, on_postgresql
from fastapi.testclient import TestClient
from schema_shape import differences, shape
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    Integer,
    MetaData,
    String,
    inspect,
    text,
)
from sqlalchemy.engine import Engine

from modelharbor import db, schema
from modelharbor.app import create_app
from modelharbor.catalog.models import UTCDateTime
from modelharbor.config import Settings
from modelharbor.db import Base, make_engine, new_session
from modelharbor.schema import SchemaError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import new_migration  # noqa: E402

# The tables as builds of these commits made them, written out by SQLAlchemy from their models:
# the first with tiers, the first whose startup added columns, the last with the table workload.
OLD = Path(__file__).parent / "old_schemas"
BUILDS = ["4fab49d", "ab1d710", "0880dc2"]
HEAD = schema.versions()[-1]

# What a row of an old database holds where any value will not do.
VALUES = {("copy", "state"): "verified", ("transfer_job", "state"): "done",
          ("transfer_job", "action"): "copy", ("dependency", "kind"): "draft",
          ("dependency", "requires_id"): 2, ("tier", "role"): "serving", ("tier", "level"): 1,
          ("tier", "root"): "/opt/ai/models", ("tier", "folder"): None,
          ("tier", "local_root"): None, ("tier", "local_agent"): True,
          ("artifact", "format"): "gguf", ("artifact", "storage_policy"): "pinned",
          ("artifact", "superseded_by_id"): None, ("artifact", "folder"): None,
          ("artifact", "update_state"): None}


def _engine(folder: Path, name: str = "t") -> Engine:
    return make_engine(database_url(folder, name))


def _old(engine: Engine, build: str) -> None:
    """A database as `build` left it, with a row in every table and two artifacts."""
    ddl = (OLD / f"{build}.{engine.dialect.name}.sql").read_text(encoding="utf-8")
    with engine.begin() as conn:
        for statement in ddl.split(";\n"):
            if statement.strip():
                conn.exec_driver_sql(statement)
        tables = MetaData()
        tables.reflect(conn)
        for table in tables.sorted_tables:
            for n in (1, 2) if table.name == "artifact" else (1,):
                conn.execute(table.insert().values({
                    c.name: VALUES.get((table.name, c.name), _value(c, n))
                    for c in table.columns}))


def _value(column: Column, n: int):
    kind = column.type
    if column.foreign_keys:
        return 1
    if column.primary_key and isinstance(kind, Integer):
        return n
    if isinstance(kind, Enum):
        return kind.enums[0]
    if isinstance(kind, DateTime):
        return dt.datetime(2026, 12, 11, 10, 11, 12, tzinfo=dt.UTC)
    if isinstance(kind, Boolean):
        return False
    if isinstance(kind, Integer | Float):
        return n
    return f"{column.name[:8]}-{n}" if isinstance(kind, String) else []


def _rows(engine: Engine) -> dict[str, list[dict]]:
    quote = engine.dialect.identifier_preparer.quote
    with engine.connect() as conn:
        return {t: [dict(r) for r in conn.execute(text(f"SELECT * FROM {quote(t)}")).mappings()]
                for t in inspect(conn).get_table_names()}


def _version(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return schema.version(conn)


@pytest.fixture
def later(tmp_path, monkeypatch):
    """Give this build one more migration, whose upgrade() runs the lines given."""
    folder = tmp_path / "later"
    folder.mkdir()
    monkeypatch.setattr(schema, "VERSIONS", [*schema.VERSIONS, folder])
    number = f"{int(HEAD) + 1:04}"

    def add(*lines: str) -> str:
        body = "\n".join(f"    {line}" for line in lines)
        (folder / f"{number}_later.py").write_text(
            "import sqlalchemy as sa\nfrom alembic import op\n\n"
            f'revision = "{number}"\ndown_revision = "{HEAD}"\n\n\ndef upgrade():\n{body}\n',
            encoding="utf-8")
        return number

    add.folder = folder
    return add


ADD_COLOUR = ('with op.batch_alter_table("artifact") as batch:',
              '    batch.add_column(sa.Column("colour", sa.String(9), nullable=False,'
              ' server_default="blue"))',
              '    batch.create_check_constraint("ck_colour", "length(colour) > 0")')


# ------------------------------------------------------------------ what a migration changes
def test_0002_gives_entries_the_whole_label_of_their_files(tmp_path):
    """Issue 376: a label the parser cut is the whole one now, unless the entry's files do not
    all carry it."""
    engine = _engine(tmp_path)
    with schema.exclusive(engine, foreign_keys=False) as conn:
        command.upgrade(schema.config(conn), "0001")
    mmproj = "mmproj-m-F16.gguf"
    entries = {   # alias: (source, stored label, files, label after)
        "p": ("huggingface", "Q4_K", ["m-Q4_K_P.gguf", mmproj], "Q4_K_P"),
        "xxs": ("huggingface", "Q3_K", ["m-q3_k_xxs-00001-of-00002.gguf"], "Q3_K_XXS"),
        "table": ("huggingface", "Q3_K",
                  ["m-Q3_K_XXS-main.gguf", "engram/m-engram-BF16.gguf"], "Q3_K_XXS"),
        "plain": ("huggingface", "Q4_K", ["m.Q4_K.gguf"], "Q4_K"),
        "medium": ("huggingface", "Q4_K_M", ["m-Q4_K_M.gguf"], "Q4_K_M"),
        "merged": ("huggingface", "Q3_K", ["m-Q3_K.gguf", "m-Q3_K_XXS.gguf"], "Q3_K"),
        "local": ("local", "Q4_K", ["m-Q4_K_P.gguf"], "Q4_K"),
        "empty": ("huggingface", "Q4_K", [], "Q4_K"),
    }
    meta = MetaData()
    meta.reflect(engine)
    artifact, files, tier, found = (meta.tables[t] for t in (
        "artifact", "artifact_file", "tier", "found_model"))

    def row(table, **values):
        return {c.name: _value(c, 1) for c in table.columns
                if not c.nullable and c.name != "id"} | values

    with engine.begin() as conn:
        for n, (alias, (source, label, paths, _)) in enumerate(entries.items(), 1):
            conn.execute(artifact.insert().values(row(
                artifact, id=n, alias=alias, source=source, format="gguf", quantization=label)))
            for path in paths:
                conn.execute(files.insert().values(row(files, artifact_id=n, path=path)))
        conn.execute(tier.insert().values(row(tier, id=1)))
        for path, key, name in (("a", "Q4_K", "m-Q4_K_P.gguf"), ("b", "Q4_K", "m-Q4_K.gguf"),
                                ("c", "Q4_K", "m-Q4_K_P.gguf"), ("c", "Q4_K_P", "m-Q4_K_P.gguf"),
                                ("d", "Q4_K", "m-Q4_K_P-main.gguf")):
            conn.execute(found.insert().values(row(
                found, tier_id=1, path=path, key=key, quantization=key, format="gguf",
                files=[{"path": name, "size": 1}, {"path": "m-ngram-Q8_0.gguf", "size": 1}],
                extras=[], state="ignored")))
    schema.upgrade(engine)
    with engine.connect() as conn:
        assert dict(conn.execute(text("SELECT alias, quantization FROM artifact")).all()) == {
            alias: after for alias, (*_, after) in entries.items()}
        assert conn.execute(text("SELECT path, key, quantization, state FROM found_model "
                                 "ORDER BY path, key")).all() == [
            ("a", "Q4_K_P", "Q4_K_P", "ignored"), ("b", "Q4_K", "Q4_K", "ignored"),
            ("c", "Q4_K", "Q4_K", "ignored"), ("c", "Q4_K_P", "Q4_K_P", "ignored"),
            ("d", "Q4_K_P", "Q4_K_P", "ignored")]
    engine.dispose()


# ------------------------------------------------------------------ models and migrations
def test_the_migrations_make_exactly_what_the_models_declare(tmp_path):
    """When this fails, a model changed without a migration, or the other way round: see
    docs/architecture.md, "Schema version", for how to add one."""
    made, declared = _engine(tmp_path, "made"), _engine(tmp_path, "declared")
    schema.upgrade(made)
    Base.metadata.create_all(declared)
    assert differences(made, declared) == []
    assert _version(made) == HEAD
    made.dispose()
    declared.dispose()


def test_the_versions_are_numbered_in_one_line():
    files = sorted(p.name for v in schema.VERSIONS for p in v.glob("*.py"))
    assert schema.versions() == [f"{n:04}" for n in range(1, len(files) + 1)]
    assert [f[:5] for f in files] == [f"{v}_" for v in schema.versions()]


# ------------------------------------------------------------------ older databases
@pytest.mark.parametrize("build", BUILDS)
def test_a_database_from_before_versions_is_taken_over_with_every_row(tmp_path, build):
    engine, declared = _engine(tmp_path), _engine(tmp_path, "declared")
    _old(engine, build)
    rows, workload = _rows(engine), shape(engine)["workload"]
    schema.upgrade(engine)
    after = _rows(engine)
    for table, before in rows.items():
        assert [{k: r[k] for k in b} for b, r in zip(before, after[table], strict=True)] == before
    # What no build uses any more stays: the table workload, and the first builds' own way to
    # place an artifact, which a new row need not fill in.
    assert shape(engine)["workload"] == workload
    Base.metadata.create_all(declared)
    left = [d for d in differences(engine, declared)
            if d != "extra: workload" and "preferred_tier_id" not in d and "storage" not in d]
    assert left == [] and _version(engine) == HEAD
    assert all(c["nullable"] for c in inspect(engine).get_columns("artifact")
               if c["name"] in ("preferred_tier_id", "storage_policy"))
    engine.dispose()
    declared.dispose()


@pytest.mark.parametrize("build", BUILDS)
def test_the_service_starts_on_an_older_database_and_works(tmp_path, build):
    engine = _engine(tmp_path)
    _old(engine, build)
    engine.dispose()
    client = TestClient(create_app(Settings(database_url=database_url(tmp_path))))
    arts = {a["alias"]: a for a in client.get("/api/catalog/artifacts").json()}
    assert set(arts) == {"alias-1", "alias-2"}
    assert [c["state"] for c in arts["alias-1"]["copies"]] == ["verified"]
    [tier] = client.get("/api/tiers").json()
    assert (tier["local_root"], tier["folder"]) == ("/opt/ai", "models")   # tiers/upgrade.py
    assert client.get("/api/health").json()["database"]["foreign_key_violations"] == 0
    r = client.patch(f"/api/catalog/artifacts/{arts['alias-1']['id']}",
                     json={"note": "fast", "tags": ["coding"]})
    assert r.status_code == 200 and (r.json()["note"], r.json()["tags"]) == ("fast", ["coding"])
    with new_session() as session:   # a new artifact fills in no column of an old build
        session.execute(Base.metadata.tables["artifact"].insert().values(
            id=3, alias="new", repo="org/new", format="mlx"))
        session.commit()


def test_a_second_start_changes_nothing(tmp_path, caplog):
    engine = _engine(tmp_path)
    _old(engine, "ab1d710")
    schema.upgrade(engine)
    before = shape(engine), _rows(engine)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="modelharbor.db"):
        schema.upgrade(engine)
    assert (shape(engine), _rows(engine)) == before and caplog.records == []
    engine.dispose()


def test_rows_that_refer_to_a_missing_row_are_kept(tmp_path, caplog):
    """An earlier startup added a column without its foreign key, so such rows can exist."""
    engine = _engine(tmp_path)
    _old(engine, "0880dc2")
    with engine.begin() as conn:
        if on_postgresql():
            conn.exec_driver_sql("ALTER TABLE tier DROP CONSTRAINT tier_agent_id_fkey")
    if on_postgresql():
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE tier SET agent_id = 99")
    else:
        with sqlite3.connect(engine.url.database) as plain:   # its foreign keys are off
            plain.execute("UPDATE tier SET agent_id = 99")
        plain.close()
    with caplog.at_level(logging.WARNING):
        db.init_db(database_url(tmp_path))
    assert [t["agent_id"] for t in _rows(engine)["tier"]] == [99]
    assert ["agent_id", "agent"] in [[*f["constrained_columns"], f["referred_table"]]
                                     for f in inspect(engine).get_foreign_keys("tier")]
    assert any("tier" in r.getMessage() for r in caplog.records)
    engine.dispose()


def test_a_database_of_the_first_two_builds_is_refused_and_not_changed(tmp_path):
    """They kept the name of a copy's tier and no tiers."""
    engine = _engine(tmp_path)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE copy (id INTEGER PRIMARY KEY, tier VARCHAR(40))")
        conn.exec_driver_sql("INSERT INTO copy VALUES (1, 'nas-flash')")
    with pytest.raises(SchemaError, match="Nothing in it was changed"):
        schema.upgrade(engine)
    assert _rows(engine) == {"copy": [{"id": 1, "tier": "nas-flash"}]}
    engine.dispose()


# ------------------------------------------------------------------ newer databases
def test_a_database_of_a_newer_build_is_refused_and_not_changed(settings):
    create_app(settings)
    with new_session() as session:
        session.execute(text("UPDATE schema_version SET version_num = '9999'"))
        session.commit()
    engine = make_engine(settings.database_url)
    before = shape(engine), _rows(engine)
    with pytest.raises(SystemExit) as stop:   # Python prints its text and exits with 1
        create_app(settings)
    assert str(stop.value).startswith(
        f"modelharbor: the database has schema version 9999, and this build knows versions up to "
        f"{HEAD}: a newer build of ModelHarbor has used it.")
    assert "backup" in str(stop.value)
    assert (shape(engine), _rows(engine)) == before
    engine.dispose()


# ------------------------------------------------------------------ later migrations
@pytest.mark.parametrize("build", [None, "0880dc2"])
def test_a_later_migration_keeps_every_row_and_what_refers_to_it(tmp_path, later, build):
    """`artifact` is the hard case: on SQLite the table is made again, and others refer to it."""
    engine = _engine(tmp_path)
    if build:
        _old(engine, build)
    else:
        _old(engine, "0880dc2")
        schema.upgrade(engine)   # by the build before the later migration
    number = later(*ADD_COLOUR)
    rows = _rows(engine)
    declared = _engine(tmp_path, "declared")
    Base.metadata.create_all(declared)
    schema.upgrade(engine)
    assert _version(engine) == number
    after = _rows(engine)
    assert [a.pop("colour") for a in after["artifact"]] == ["blue", "blue"]
    assert {t: len(r) for t, r in rows.items()}.items() <= {
        t: len(r) for t, r in after.items()}.items()
    assert [a["alias"] for a in after["artifact"]] == ["alias-1", "alias-2"]
    got = [d.split(": has")[0] for d in differences(engine, declared) if d != "extra: workload"]
    assert got == ["artifact: checks", "artifact: column colour"]
    engine.dispose()
    declared.dispose()


def test_the_steps_the_documentation_names_work(tmp_path, later):
    """docs/architecture.md, "Schema version": a rename, and a new value of an enum."""
    engine, declared = _engine(tmp_path), _engine(tmp_path, "declared")
    _old(engine, "0880dc2")
    schema.upgrade(engine)
    later('with op.batch_alter_table("tier") as batch_op:',
          '    batch_op.alter_column("host", new_column_name="machine")',
          'if op.get_bind().dialect.name == "postgresql":',
          '    op.execute("ALTER TYPE jobstate ADD VALUE IF NOT EXISTS \'paused\'")')
    before = [t["host"] for t in _rows(engine)["tier"]]
    schema.upgrade(engine)
    assert [t["machine"] for t in _rows(engine)["tier"]] == before
    Base.metadata.create_all(declared)
    # Nothing else of the table changed: its CHECK, keys and unique name are still there.
    got = [d.split(": has")[0] for d in differences(engine, declared) if d != "extra: workload"]
    assert got == ["enum types: jobstate"] * on_postgresql() + [
        "tier: column host", "tier: column machine"]
    engine.dispose()
    declared.dispose()


@pytest.mark.parametrize("build", [None, "4fab49d", "0880dc2"])
def test_a_migration_that_fails_leaves_the_database_as_it_was(tmp_path, later, build):
    engine = _engine(tmp_path)
    if build:
        _old(engine, build)
    else:
        schema.upgrade(engine)
    before = shape(engine), _rows(engine), _version(engine)
    later(*ADD_COLOUR, 'op.execute("DELETE FROM copy")', 'op.execute("DROP TABLE not_there")')
    with pytest.raises(SchemaError, match="nothing in it was changed: .*not_there"):
        schema.upgrade(engine)
    assert (shape(engine), _rows(engine), _version(engine)) == before
    engine.dispose()


@pytest.mark.parametrize("build", [None, "0880dc2"])
def test_a_migration_that_would_lose_a_row_others_refer_to_is_undone(tmp_path, later, build):
    engine = _engine(tmp_path)
    _old(engine, "0880dc2")
    if build is None:
        schema.upgrade(engine)
    before = shape(engine), _rows(engine)
    later('op.execute("DELETE FROM artifact WHERE id = 2")')
    with pytest.raises(SchemaError, match="nothing (was|in it was) changed"):
        schema.upgrade(engine)
    assert (shape(engine), _rows(engine)) == before
    engine.dispose()


def test_the_helper_writes_a_migration_that_works(tmp_path, later, monkeypatch):
    """scripts/new_migration.py, for a new column, a new index and a new table."""
    models = MetaData()
    for table in Base.metadata.sorted_tables:
        table.to_metadata(models)
    models.tables["artifact"].append_column(Column("tasted", UTCDateTime))
    models.tables["tier"].append_column(Column("shelf", String(20), index=True))
    monkeypatch.setattr(new_migration, "Base", type("Base", (), {"metadata": models}))
    engine, declared = _engine(tmp_path), _engine(tmp_path, "declared")
    _old(engine, "0880dc2")

    path = new_migration.write("Add tasted and shelf")
    written = path.read_text(encoding="utf-8")
    assert path.parent == later.folder
    assert path.name == f"{int(HEAD) + 1:04}_add_tasted_and_shelf.py"
    assert "modelharbor" not in written and b"\r" not in path.read_bytes()
    schema.upgrade(engine)
    models.create_all(declared)
    assert [d for d in differences(engine, declared) if d != "extra: workload"] == []
    engine.dispose()
    declared.dispose()


# ------------------------------------------------------------------ two processes at once
START = """
import sys
from modelharbor.app import create_app
from modelharbor.config import Settings, TierConfig
print("ready", flush=True)
sys.stdin.readline()
create_app(Settings(database_url=sys.argv[1], tiers=[
    TierConfig(name="ssd", level=1, role="serving", host="h", folder="models"),
    TierConfig(name="nas", level=2, role="ready", host="h", folder="models")]))
"""


@pytest.mark.parametrize("build", [None, "4fab49d"])
def test_services_that_start_together_change_the_database_once(tmp_path, build):
    url = database_url(tmp_path)
    engine = make_engine(url)
    if build:
        _old(engine, build)
    engine.dispose()
    started = [subprocess.Popen([sys.executable, "-c", START, url], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
               for _ in range(4)]
    assert [p.stdout.readline() for p in started] == ["ready\n"] * 4
    for p in started:   # all loaded: now, at the same moment
        p.stdin.write("\n")
        p.stdin.flush()
    said = [p.communicate(timeout=120)[1] for p in started]
    assert [p.returncode for p in started] == [0] * 4, said
    rows = _rows(engine)
    assert [r["version_num"] for r in rows["schema_version"]] == [HEAD]
    assert sorted(t["name"] for t in rows["tier"]) == (["name-1"] if build else ["nas", "ssd"])
    engine.dispose()


def test_a_database_another_process_holds_is_refused_after_a_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(schema, "WAIT_S", 0.2)
    engine, other = _engine(tmp_path), _engine(tmp_path)
    with schema.exclusive(other), pytest.raises(SchemaError, match="in use by another process"):
        schema.upgrade(engine)
    schema.upgrade(engine)
    assert _version(engine) == HEAD
    engine.dispose()
    other.dispose()


def test_a_database_without_its_version_table_is_taken_over(settings):
    """As the tests that imitate an older database make one (databases.forget_version)."""
    client = TestClient(create_app(settings))
    client.post("/api/catalog/import/registry")
    with new_session() as session:
        session.execute(text("ALTER TABLE artifact DROP COLUMN user_note"))
        forget_version(session)
        session.commit()
    client = TestClient(create_app(settings))
    arts = {a["alias"]: a for a in client.get("/api/catalog/artifacts").json()}
    assert set(arts) == {"big", "big-draft"} and arts["big"]["note"] is None
