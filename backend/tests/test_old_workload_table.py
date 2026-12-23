"""A database an older version made still has the `workload` table (issue 269). Nothing reads
it, startup leaves it alone, and its foreign key to `artifact` breaks nothing."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from test_import import Q4, REPO, _import, _make, _one, _put
from test_import_cleanup import _labels, _one_found, _refuse

from modelharbor.app import create_app
from modelharbor.catalog.models import Artifact
from modelharbor.db import new_session

# As create_all wrote it before the table was removed from the code.
OLD_TABLE = """CREATE TABLE workload (
    id INTEGER NOT NULL,
    name VARCHAR(100) NOT NULL,
    artifact_id INTEGER NOT NULL,
    engine VARCHAR(40) NOT NULL,
    profile JSON,
    local_only BOOLEAN NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (name),
    FOREIGN KEY(artifact_id) REFERENCES artifact (id)
)"""


def _sql(statement: str, **values):
    with new_session() as session:
        result = session.execute(text(statement), values)
        out = result.all() if result.returns_rows else None
        session.commit()
        return out


def _point_at(artifact_id: int, name: str = "chat", row: int = 1) -> None:
    _sql("INSERT INTO workload (id, name, artifact_id, engine, local_only) "
         "VALUES (:id, :name, :art, 'omlx', :no)", id=row, name=name, art=artifact_id, no=False)


def _artifact(alias: str) -> int:
    with new_session() as session:
        art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx")
        session.add(art)
        session.commit()
        return art.id


def _delete(artifact_id: int) -> None:
    with new_session() as session:
        session.delete(session.get_one(Artifact, artifact_id))
        session.commit()


def _tables() -> set[str]:
    with new_session() as session:
        return set(inspect(session.connection()).get_table_names())


@pytest.fixture
def env(tmp_path):
    """The service started again on a database that has the old table, empty."""
    client, worker, _, root = _make(tmp_path)
    _sql(OLD_TABLE)
    return _restart(client, worker), worker, root


def _restart(client, worker) -> TestClient:
    app = create_app(worker.settings)
    app.state.hf = client.app.state.hf
    return TestClient(app)


def test_a_new_database_does_not_get_the_table(client):
    assert "workload" not in _tables() and "front_door_workload" in _tables()


def test_an_empty_old_table_stays_and_does_not_stop_a_delete(env):
    client, _, _ = env
    database = client.get("/api/health").json()["database"]
    assert database["foreign_key_violations"] == 0 and "workload" in _tables()
    _delete(_artifact("m"))
    assert _labels(client) == []


def test_an_empty_old_table_does_not_stop_a_refused_import_from_dropping_its_entry(
        env, monkeypatch):
    client, worker, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    found = _one(client, worker)
    _refuse(monkeypatch)
    assert _import(client, found["id"]).status_code == 201
    worker.tick()
    assert _labels(client) == [] and client.get("/api/jobs").json()["jobs"] == []


def test_rows_in_the_old_table_survive_a_start_and_guard_nothing(env):
    client, worker, _ = env
    used, other = _artifact("used"), _artifact("other")
    _point_at(used)
    client = _restart(client, worker)
    assert client.get("/api/health").json()["database"]["foreign_key_violations"] == 0
    assert _sql("SELECT name, artifact_id FROM workload") == [("chat", used)]
    assert {a["label"]: a["in_use"] for a in client.get("/api/catalog/artifacts").json()} == {
        "used": [], "other": []}
    _delete(other)   # a row pointing elsewhere is no obstacle
    assert _labels(client) == ["used"]


def test_an_entry_an_old_row_points_to_stays_and_the_reason_names_the_manual_step(
        env, monkeypatch, caplog):
    client, worker, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    found = _one(client, worker)
    error = "cannot read m-Q4.gguf " + "x" * 600   # longer than a job's detail may be
    _refuse(monkeypatch, error)
    r = _import(client, found["id"])
    assert r.status_code == 201, r.text
    _point_at(r.json()["artifact"]["id"])
    with caplog.at_level(logging.WARNING, logger="modelharbor.jobs"):
        worker.tick()

    # The import ended as any failed one does; only its entry and its record are still here.
    assert _labels(client) == ["m-gguf-q4"]
    job, = client.get("/api/jobs").json()["jobs"]
    assert job["state"] == "failed" and job["detail"].startswith("cannot read m-Q4.gguf x")
    assert len(job["detail"]) == 500
    assert "Drop that table by hand" in job["detail"]
    assert 'docs/architecture.md, "The old workload table"' in job["detail"]
    assert "Drop that table by hand" in caplog.text
    after = _one_found(client, found["id"])
    assert after["state"] == "new" and after["import_error"].startswith("cannot read m-Q4.gguf x")
    assert _sql("SELECT count(*) FROM workload") == [(1,)]

    # The documented step, then the user dismisses the failed import: the entry goes.
    _sql("DROP TABLE workload")
    client = _restart(client, worker)
    assert "workload" not in _tables()   # a start does not make it again
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    assert _labels(client) == [] and client.get("/api/jobs").json()["jobs"] == []
