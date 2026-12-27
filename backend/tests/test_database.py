"""The database: SQLite enforces foreign keys, startup checks them, and the suite runs on the
database it was asked for (docs/adr/0002)."""

from __future__ import annotations

import logging
import sqlite3

import pytest
from databases import on_postgresql
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Copy,
    CopyState,
    FoundModel,
    JobState,
    MoveRequest,
    Scan,
    StagingCleanup,
    Tier,
    TierReadOnly,
    TransferJob,
)
from modelharbor.config import Settings, load_settings
from modelharbor.db import engine_url, new_session


def test_the_suite_runs_on_the_database_it_was_asked_for(client):
    db = client.get("/api/health").json()["database"]
    assert db == {"dialect": "postgresql" if on_postgresql() else "sqlite",
                  "foreign_key_violations": 0}


def test_the_service_is_live_while_its_database_is_away(settings, monkeypatch):
    """What the image's health check asks. An orchestrator restarts a container that fails it,
    which would end the running jobs and not bring the database back. Requests that wait for the
    database can hold every worker thread, so the answer needs none."""
    client = TestClient(create_app(settings), raise_server_exceptions=False)

    def away():
        raise OperationalError("SELECT 1", {}, Exception("the server is gone"))

    monkeypatch.setattr("modelharbor.app.new_session", away)
    assert client.get("/api/health").status_code == 500

    async def no_thread(*_, **__):
        raise RuntimeError("every worker thread waits for the database")

    monkeypatch.setattr("fastapi.routing.run_in_threadpool", no_thread)
    monkeypatch.setattr("fastapi.dependencies.utils.run_in_threadpool", no_thread)
    assert client.get("/api/tiers").status_code == 500
    r = client.get("/api/live")
    assert (r.status_code, r.json()) == (200, {"ok": True})


def test_a_row_that_refers_to_a_missing_row_is_refused(client):
    with new_session() as session:
        art = Artifact(alias="a", repo="o/a", format="mlx")
        session.add(art)
        session.commit()
        session.add(Copy(artifact_id=art.id, tier_id=999, path="p", state=CopyState.verified))
        with pytest.raises(IntegrityError):
            session.commit()


@pytest.mark.skipif(on_postgresql(), reason="PostgreSQL never stores such a row")
def test_startup_counts_and_logs_rows_that_refer_to_missing_rows_and_keeps_them(
        settings, caplog):
    TestClient(create_app(settings))   # a database as an older version left it
    path = settings.database_url.removeprefix("sqlite:///")
    with sqlite3.connect(path) as conn:   # foreign keys are off on a plain connection
        conn.execute("INSERT INTO copy (artifact_id, tier_id, path, state) "
                     "VALUES (41, 42, 'p', 'verified')")

    with caplog.at_level(logging.WARNING, logger="modelharbor.db"):
        client = TestClient(create_app(settings))   # starts all the same
    assert client.get("/api/health").json()["database"]["foreign_key_violations"] == 2
    logged = [r.getMessage() for r in caplog.records]
    assert sum("copy row" in m and "does not exist" in m for m in logged) == 2
    with new_session() as session:   # nothing is deleted
        assert session.scalar(select(Copy.artifact_id)) == 41


def test_removing_a_tier_removes_the_history_that_refers_to_it(client):
    with new_session() as session:
        ssd, flash = session.scalars(select(Tier).order_by(Tier.level)).all()
        art = Artifact(alias="a", repo="o/a", format="mlx")
        session.add(art)
        session.flush()
        session.add_all([
            TransferJob(op="copy", artifact_id=art.id, tier_id=flash.id,
                        source_tier_id=ssd.id, state=JobState.done, rule="user", reason="r"),
            TransferJob(op="copy", artifact_id=art.id, tier_id=ssd.id,
                        source_tier_id=flash.id, state=JobState.failed, rule="user",
                        reason="r"),
            Scan(tier_id=flash.id, state="done"),
            FoundModel(tier_id=flash.id, path="x", key="default", layout="flat",
                       format="gguf"),
            MoveRequest(artifact_id=art.id, tier_id=flash.id, source="ui", state="done"),
            StagingCleanup(tier_id=flash.id, folder="s/job1"),
        ])
        agent = Agent(name="ai-01", token_sha256="0" * 64)
        session.add(agent)
        session.flush()
        session.add_all([TierReadOnly(tier_id=flash.id, agent_id=agent.id),
                         TierReadOnly(tier_id=ssd.id, agent_id=agent.id)])
        session.commit()
        flash_id, ssd_id = flash.id, ssd.id

    assert client.delete(f"/api/tiers/{flash_id}").status_code == 204
    with new_session() as session:
        assert session.get(Tier, flash_id) is None
        for model in (TransferJob, Scan, FoundModel, MoveRequest, StagingCleanup):
            assert session.scalars(select(model)).all() == [], model.__name__
        # The read-only setting goes with the tier; the other tier's stays.
        assert [r.tier_id for r in session.scalars(select(TierReadOnly))] == [ssd_id]


def test_removing_an_agent_removes_the_read_only_settings_for_it(client):
    with new_session() as session:
        ssd, flash = session.scalars(select(Tier).order_by(Tier.level)).all()
        gone, kept = Agent(name="gone", token_sha256="0" * 64), \
            Agent(name="kept", token_sha256="1" * 64)
        session.add_all([gone, kept])
        session.flush()
        session.add_all([TierReadOnly(tier_id=t.id, agent_id=a.id)
                         for t in (ssd, flash) for a in (gone, kept)])
        session.commit()
        gone_id, kept_id = gone.id, kept.id

    assert client.delete(f"/api/agents/{gone_id}").status_code == 204
    with new_session() as session:
        assert session.get(Agent, gone_id) is None
        rows = session.scalars(select(TierReadOnly).order_by(TierReadOnly.tier_id)).all()
        assert [r.agent_id for r in rows] == [kept_id, kept_id]
    tiers = client.get("/api/tiers").json()
    assert [t["read_only_agents"] for t in tiers] == [[kept_id], [kept_id]]


def test_a_tier_with_an_open_job_or_scan_is_not_removed(client):
    with new_session() as session:
        ssd, flash = session.scalars(select(Tier).order_by(Tier.level)).all()
        art = Artifact(alias="a", repo="o/a", format="mlx")
        session.add(art)
        session.flush()
        job = TransferJob(op="copy", artifact_id=art.id, tier_id=ssd.id,
                          source_tier_id=flash.id, state=JobState.queued, rule="user",
                          reason="r")
        session.add(job)
        session.commit()
        flash_id, job_id = flash.id, job.id

    r = client.delete(f"/api/tiers/{flash_id}")
    assert r.status_code == 409 and "under way" in r.json()["detail"]
    with new_session() as session:
        session.get(TransferJob, job_id).state = JobState.cancelled
        session.add(Scan(tier_id=flash_id, state="queued"))
        session.commit()
    r = client.delete(f"/api/tiers/{flash_id}")
    assert r.status_code == 409 and "scan" in r.json()["detail"]


def test_a_postgresql_url_without_a_driver_uses_psycopg():
    assert engine_url("postgresql://u@db.example.lan/mh") == \
        "postgresql+psycopg://u@db.example.lan/mh"
    assert engine_url("sqlite:///x.db") == "sqlite:///x.db"


def test_a_password_in_the_config_file_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "harbor.yml"
    path.write_text("database_url: postgresql://u:secret@db.example.lan/mh\n",
                    encoding="utf-8")
    with pytest.raises(ValueError, match="holds a password"):
        load_settings(path)

    path.write_text("database_url: postgresql://u@db.example.lan/mh\n", encoding="utf-8")
    assert load_settings(path).database_url == "postgresql://u@db.example.lan/mh"
    monkeypatch.setenv("MODELHARBOR_DATABASE_URL", "postgresql://u:pw@db.example.lan/other")
    assert load_settings(path).database_url.endswith("/other")
    assert Settings().database_url.startswith("sqlite")


def test_a_job_another_claimant_took_first_is_not_claimed_again(client, settings,
                                                                 monkeypatch):
    """The claim is a compare-and-set on the job's state. On PostgreSQL a second UPDATE of
    the same row waits for the first to commit and then finds the state changed, so both
    databases hand a job out once."""
    from modelharbor.tiers import dispatch

    with new_session() as mine, new_session() as theirs:
        tier = mine.scalars(select(Tier).order_by(Tier.level)).first()
        art = Artifact(alias="a", repo="o/a", format="mlx", revision="a" * 40)
        mine.add(art)
        mine.flush()
        job = TransferJob(op="download", artifact_id=art.id, tier_id=tier.id,
                          state=JobState.queued, rule="user", reason="r")
        mine.add(job)
        mine.commit()
        seen = mine.get(TransferJob, job.id)   # this claimant read it while queued
        assert seen.state == JobState.queued

        theirs.get(TransferJob, job.id).state = JobState.running   # the other one won
        theirs.commit()

        monkeypatch.setattr(dispatch, "candidates", lambda *a, **k: [seen])
        assert dispatch.claim(mine, settings) is None
        mine.refresh(seen)
        assert seen.state == JobState.running and seen.attempts == 0
