"""Automation rules, proposed jobs and move requests, through the HTTP API with the local
agent working on temp folders."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select

from modelharbor.agent.local import Worker, copy_dir
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    Tier,
    TransferJob,
    Workload,
    utcnow,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.automation import Automation

LONG_AGO = utcnow() - dt.timedelta(days=60)


@pytest.fixture
def env(tmp_path):
    """Three tiers in temp folders on this machine, local agent on. ssd holds 10 kB."""
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=0.00001)
               for i, (n, r) in enumerate(
                   (("ssd", "serving"), ("flash", "ready"), ("archive", "archive")), start=1)],
    )
    s.llm.enabled = False
    for t in s.tiers:   # the local agent does every tier's file work
        t.local_agent = True
    client = TestClient(create_app(s))
    # The archive rule would propose an archive copy of every artifact; the tests of it
    # switch it back on.
    _set(client, archive="off")
    return client, Worker(s), tmp_path


def _add(alias: str, on: tuple[str, ...] = ("flash",), size: int = 2048,
         hot_since: dt.datetime | None = None, protected: bool = False) -> int:
    """An automatic artifact with real files and a verified copy on each tier in `on`."""
    data = alias.encode() * (size // len(alias) + 1)
    data = data[:size]
    with new_session() as session:
        art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision="a" * 40,
                       total_bytes=size, protected=protected)
        art.files.append(ArtifactFile(path="model.safetensors", size=size,
                                      sha256=hashlib.sha256(data).hexdigest()))
        for name in on:
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            target = copy_dir(tier, art) / "model.safetensors"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            session.add(Copy(artifact=art, tier=tier, path=str(copy_dir(tier, art)),
                             state=CopyState.verified,
                             verified_at=hot_since if name == "ssd" else utcnow()))
        session.commit()
        return art.id


def _set(client, **changes):
    body = client.get("/api/automation").json()["settings"] | changes
    r = client.put("/api/automation", json=body)
    assert r.status_code == 200, r.text
    return r.json()["settings"]


def _copies(client, alias: str) -> dict[str, str]:
    art = next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)
    return {c["tier"]: c["state"] for c in art["copies"]}


def _jobs(client) -> list[tuple[str, str, str, str, str]]:
    return [(j["op"], j["artifact"], j["tier"], j["rule"], j["state"])
            for j in reversed(client.get("/api/jobs").json()["jobs"])]


def _job_id(client, state: str = "proposed") -> int:
    return next(j["id"] for j in client.get("/api/jobs").json()["jobs"] if j["state"] == state)


def _move(client, artifact, tier, **body):
    return client.post("/api/moves", json={"artifact": artifact, "tier": tier} | body)


# ------------------------------------------------------------------ rule modes
def test_rules_propose_by_default_and_run_only_after_approval(env):
    client, worker, _ = env
    assert client.get("/api/automation").json()["settings"]["idle"] == "propose"
    _add("old", on=("ssd", "flash"), hot_since=LONG_AGO)
    worker.tick()
    assert _jobs(client) == [("remove", "old", "ssd", "idle", "proposed")]
    assert _copies(client, "old") == {"ssd": "verified", "flash": "verified"}
    worker.tick()   # a proposal is not repeated or run on its own
    assert len(_jobs(client)) == 1

    assert client.post(f"/api/jobs/{_job_id(client)}/approve").status_code == 200
    worker.tick()
    assert _jobs(client) == [("remove", "old", "ssd", "idle", "done")]
    assert _copies(client, "old") == {"flash": "verified"}


def test_an_automatic_rule_runs_without_approval(env):
    client, worker, root = env
    _set(client, idle="auto")
    _add("old", on=("ssd", "flash"), hot_since=LONG_AGO)
    _add("fresh", on=("ssd", "flash"), hot_since=utcnow())
    worker.tick()
    assert _jobs(client) == [("remove", "old", "ssd", "idle", "done")]
    assert _copies(client, "fresh") == {"ssd": "verified", "flash": "verified"}
    assert not (root / "ssd" / "hf" / "org" / "old").exists()


def test_a_rule_that_is_off_does_nothing(env):
    client, worker, _ = env
    _set(client, idle="off")
    _add("old", on=("ssd", "flash"), hot_since=LONG_AGO)
    worker.tick()
    assert _jobs(client) == []


def test_idle_days_is_the_users_setting(env):
    client, worker, _ = env
    _set(client, idle="auto", idle_days=90)
    _add("old", on=("ssd", "flash"), hot_since=LONG_AGO)   # 60 days
    worker.tick()
    assert _jobs(client) == []
    _set(client, idle_days=30)
    worker.tick()
    assert _copies(client, "old") == {"flash": "verified"}


def test_an_idle_model_whose_only_copy_is_served_goes_to_a_ready_tier_first(env):
    client, worker, _ = env
    _set(client, idle="auto")
    _add("only", on=("ssd",), hot_since=LONG_AGO)
    worker.tick()
    assert _jobs(client) == [("copy", "only", "flash", "idle", "done"),
                             ("remove", "only", "ssd", "idle", "done")]
    assert _copies(client, "only") == {"flash": "verified"}


def test_the_last_copy_is_never_removed_and_waits_for_room_on_a_ready_tier(env):
    client, worker, _ = env
    _set(client, idle="auto")
    _add("filler", on=("flash",), size=8000)   # flash holds 9 kB under high water
    _add("only", on=("ssd",), hot_since=LONG_AGO)
    worker.tick()
    assert _jobs(client) == [] and _copies(client, "only") == {"ssd": "verified"}
    waiting = client.get("/api/jobs").json()["waiting"]
    assert [(w["artifact"], w["reason"]) for w in waiting] == [
        ("only", "waiting: no room on a ready tier to take it off ssd")]


def test_with_no_archive_tier_the_last_copy_waits_as_before(tmp_path):
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=0.00001, local_agent=True)
               for i, (n, r) in enumerate((("ssd", "serving"), ("flash", "ready")), start=1)],
    )
    s.llm.enabled = False
    client, worker = TestClient(create_app(s)), Worker(s)
    _set(client, idle="auto")
    _add("only", on=("ssd",), hot_since=LONG_AGO)
    worker.tick()
    assert _jobs(client) == [] and _copies(client, "only") == {"ssd": "verified"}
    waiting = client.get("/api/jobs").json()["waiting"]
    assert [(w["artifact"], w["reason"]) for w in waiting] == [
        ("only", "no other verified copy on a colder tier")]


def test_a_dismissed_proposal_stays_quiet(env):
    client, worker, _ = env
    _add("old", on=("ssd", "flash"), hot_since=LONG_AGO)
    worker.tick()
    assert client.post(f"/api/jobs/{_job_id(client)}/cancel").json()["detail"] == \
        "dismissed by the user"
    worker.tick()
    assert [j[-1] for j in _jobs(client)] == ["cancelled"]
    _set(client, dismiss_days=0)   # no quiet period: it is proposed again
    worker.tick()
    assert [j[-1] for j in _jobs(client)] == ["cancelled", "proposed"]


def test_setting_a_rule_to_automatic_releases_its_proposals(env):
    client, worker, _ = env
    _add("old", on=("ssd", "flash"), hot_since=LONG_AGO)
    worker.tick()
    assert _jobs(client)[0][-1] == "proposed"
    _set(client, idle="auto")
    worker.tick()
    assert _jobs(client) == [("remove", "old", "ssd", "idle", "done")]


def test_switching_a_rule_off_withdraws_its_proposals(env):
    client, worker, _ = env
    _add("old", on=("ssd", "flash"), hot_since=LONG_AGO)
    worker.tick()
    _set(client, idle="off")
    worker.tick()
    assert _jobs(client) == [("remove", "old", "ssd", "idle", "cancelled")]


def test_housekeeping_waits_for_the_time_window():
    night = Automation(idle="auto", window_start="01:00", window_end="05:00")
    at = lambda h: dt.datetime(2026, 1, 1, h, 30)  # noqa: E731
    assert night.in_window(at(2)) and not night.in_window(at(12))
    assert night.decide("idle", at(12)) == "hold" and night.decide("idle", at(2)) == "queue"
    assert night.decide("demand", at(12)) == "propose"   # demand is not housekeeping
    assert Automation(demand="auto", window_start="01:00",
                      window_end="05:00").decide("demand", at(12)) == "queue"
    assert night.decide("assigned", at(12)) == "queue"   # the user's own choice never waits
    late = Automation(window_start="22:00", window_end="04:00")
    assert late.in_window(at(23)) and late.in_window(at(3)) and not late.in_window(at(12))


def test_a_window_needs_both_ends_and_valid_times(env):
    client, _, _ = env
    body = client.get("/api/automation").json()["settings"]
    assert client.put("/api/automation", json=body | {"window_start": "01:00"}).status_code == 422
    assert client.put("/api/automation", json=body | {"window_start": "25:00",
                                                      "window_end": "02:00"}).status_code == 422
    assert client.put("/api/automation", json=body | {"idle": "always"}).status_code == 422


# ------------------------------------------------------------------ demand and pressure
def test_usage_promotes_on_demand_once_the_threshold_is_met(env):
    client, worker, _ = env
    _set(client, demand="auto", demand_uses=2)
    _add("m")
    assert client.post("/api/usage", json={"artifact": "m", "engine": "omlx"}).status_code == 204
    worker.tick()
    assert _jobs(client) == []
    client.post("/api/usage", json={"artifact": "m"})
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "demand", "done")]
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}
    assert client.post("/api/usage", json={"artifact": "nope"}).status_code == 404


def _mcp_usage(client, on: bool) -> None:
    body = client.get("/api/settings").json()["mcp_assistant"] | {"mcp_usage": on}
    assert client.put("/api/settings/mcp-assistant", json=body).status_code == 200


def test_the_service_refuses_usage_from_mcp_while_the_mode_is_off(env):
    """The service enforces the mode, not only the MCP server: a report that says its
    source is mcp is refused and records nothing."""
    client, worker, _ = env
    _set(client, demand="auto", demand_uses=1)
    _add("m")
    r = client.post("/api/usage", json={"artifact": "m", "source": "mcp"})
    assert r.status_code == 403 and "turned off" in r.json()["detail"]
    worker.tick()
    assert _jobs(client) == []
    with new_session() as session:
        assert session.scalars(select(Artifact.last_used)).one() is None

    # Other sources still count while MCP reports are off.
    for source in ("api", "agent", "gateway"):
        r = client.post("/api/usage", json={"artifact": "m", "source": source})
        assert r.status_code == 204, source
    assert client.post("/api/usage", json={"artifact": "m", "source": "x"}).status_code == 422


def test_usage_from_mcp_counts_towards_demand_when_the_mode_is_on(env):
    client, worker, _ = env
    _set(client, demand="auto", demand_uses=2)
    _add("m")
    _mcp_usage(client, True)
    assert client.post("/api/usage", json={"artifact": "m", "source": "mcp"}).status_code == 204
    worker.tick()
    assert _jobs(client) == []
    assert client.post("/api/usage", json={"artifact": "m", "source": "mcp"}).status_code == 204
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "demand", "done")]

    _mcp_usage(client, False)
    assert client.post("/api/usage", json={"artifact": "m", "source": "mcp"}).status_code == 403


def test_demand_evicts_only_when_pressure_is_automatic(env):
    client, worker, _ = env
    _set(client, demand="auto", idle="off")
    _add("old", on=("ssd", "flash"), size=6000, hot_since=LONG_AGO)
    _add("new", size=6000)   # ssd holds 9 kB under its high-water mark: both do not fit
    client.post("/api/usage", json={"artifact": "new"})
    worker.tick()
    assert _copies(client, "new") == {"flash": "verified"}
    assert any("not enough room" in w["reason"] for w in client.get("/api/jobs").json()["waiting"])

    _set(client, pressure="auto")
    worker.tick()
    assert _copies(client, "new") == {"ssd": "verified", "flash": "verified"}
    assert _copies(client, "old") == {"flash": "verified"}


def test_demand_and_pressure_both_automatic_settle(env):
    """Issue 158: three used models on the serving tier and a fourth, used last, that does not
    fit beside all three. Worker passes reach a state with no new job, and no copy or removal
    of the same model on the same tier runs twice."""
    client, worker, _ = env
    _set(client, demand="auto", pressure="auto", idle="off", demand_uses=1)
    day_ago = utcnow() - dt.timedelta(days=1)
    for alias, size in (("big", 6400), ("small-a", 800), ("small-b", 800)):
        _add(alias, on=("ssd", "flash"), size=size, hot_since=day_ago)   # 8000 of 9000
    _add("fourth", size=1500)
    for hours, alias in enumerate(("big", "small-a", "small-b", "fourth")):
        client.post("/api/usage", json={"artifact": alias})
        with new_session() as session:   # in this order, an hour apart
            art = session.scalars(select(Artifact).where(Artifact.alias == alias)).one()
            art.last_used = day_ago + dt.timedelta(hours=hours + 1)
            session.commit()

    for _ in range(20):   # worker passes, one job at a time, with a bound in case it loops
        with new_session() as session:
            jobq.reconcile(session)
            claimed = worker.agent.next_job(session)
            if claimed is None:
                break
            worker.agent.run_claimed(session, *claimed)
    else:
        pytest.fail(f"the tier does not settle: {_jobs(client)}")

    done = [j[:3] for j in _jobs(client) if j[-1] == "done"]
    assert sorted(done) == [("copy", "fourth", "ssd"), ("remove", "big", "ssd")]
    assert not [j for j in _jobs(client) if j[-1] in ("queued", "proposed", "cancelled")]
    for alias in ("fourth", "small-a", "small-b"):
        assert _copies(client, alias) == {"ssd": "verified", "flash": "verified"}
    assert _copies(client, "big") == {"flash": "verified"}
    worker.tick()   # a full pass changes nothing more
    assert sorted(j[:3] for j in _jobs(client)) == sorted(done)


def test_the_archive_rule_copies_every_model_hardest_to_replace_first(env):
    client, worker, _ = env
    _add("plain", size=1000)
    _add("served", on=("ssd",), size=1500, hot_since=utcnow())
    _add("mine", size=2000, protected=True)
    _set(client, archive="propose")
    worker.tick()
    assert _jobs(client) == [("copy", "mine", "archive", "archive", "proposed"),
                             ("copy", "served", "archive", "archive", "proposed"),
                             ("copy", "plain", "archive", "archive", "proposed")]
    _set(client, archive="auto")
    worker.tick()
    for alias, home in (("plain", "flash"), ("served", "ssd"), ("mine", "flash")):
        assert _copies(client, alias) == {home: "verified", "archive": "verified"}
    arts = {a["label"]: a["archive"] for a in client.get("/api/catalog/artifacts").json()}
    assert arts["mine"] == {"state": "archived", "detail": None}


def test_a_full_archive_makes_the_copy_wait_and_warns(env):
    client, worker, _ = env
    _add("big", size=11000)   # the archive's budget is 10 kB
    _set(client, archive="auto")
    worker.tick()
    assert _jobs(client) == []
    [art] = client.get("/api/catalog/artifacts").json()
    assert art["archive"]["state"] == "waiting"
    assert "does not fit on archive" in art["archive"]["detail"]


def test_after_the_upgrade_the_first_pass_only_proposes_archive_copies(env):
    client, worker, _ = env
    with new_session() as session:   # settings saved by the version before issue 34
        from modelharbor.catalog.models import Setting
        session.get(Setting, "automation").value = {"idle": "propose", "protected": "propose"}
        session.commit()
    for alias in ("a", "b", "c"):
        _add(alias, size=1000)
    worker.tick()
    assert sorted(_jobs(client)) == [("copy", alias, "archive", "archive", "proposed")
                                     for alias in ("a", "b", "c")]
    for alias in ("a", "b", "c"):
        assert _copies(client, alias) == {"flash": "verified"}


def test_old_rule_names_carry_over_at_startup(tmp_path):
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="h", root="/x"),
                        TierConfig(name="arch", level=3, role="archive", host="h", root="/y")])
    s.llm.enabled = False
    TestClient(create_app(s))
    with new_session() as session:   # written by the version before issue 34
        from modelharbor.catalog.models import Setting
        session.query(Setting).delete()
        session.add(Setting(key="automation", value={"idle": "propose", "protected": "auto"}))
        arch = session.scalars(select(Tier).where(Tier.name == "arch")).one()
        art = Artifact(alias="m", repo="org/m", format="mlx")
        session.add(art)
        session.flush()
        for rule, state in (("archive", JobState.queued), ("protected", JobState.proposed),
                            ("protected", JobState.cancelled)):
            session.add(TransferJob(op="copy", artifact_id=art.id, tier_id=arch.id, rule=rule,
                                    reason="old", state=state))
        session.commit()

    client = TestClient(create_app(s))   # a restart
    assert client.get("/api/automation").json()["settings"]["archive"] == "auto"
    with new_session() as session:
        from modelharbor.catalog.models import Setting
        assert "protected" not in session.get(Setting, "automation").value
        assert [j.rule for j in session.scalars(select(TransferJob).order_by(TransferJob.id))] \
            == ["retire", "archive", "archive"]
        art_id = session.scalars(select(Artifact)).one().id
        tier_id = session.scalars(select(Tier).where(Tier.name == "arch")).one().id
        session.add(TransferJob(op="copy", artifact_id=art_id, tier_id=tier_id,
                                rule="archive", reason="new", state=JobState.proposed))
        session.commit()

    _set(TestClient(create_app(s)), archive="off")   # restarts change nothing more
    client = TestClient(create_app(s))
    assert client.get("/api/automation").json()["settings"]["archive"] == "off"
    with new_session() as session:
        assert [j.rule for j in session.scalars(select(TransferJob).order_by(TransferJob.id))] \
            == ["retire", "archive", "archive", "archive"]


# ------------------------------------------------------------------ move requests
def test_a_one_time_move_to_a_hotter_tier_keeps_the_colder_copy(env):
    client, worker, _ = env
    _add("m")
    r = _move(client, "m", "ssd", note="wanted for a test")
    assert r.status_code == 201 and r.json()["state"] == "approved"
    assert r.json()["source"] == "api" and r.json()["remove_hotter"] is False
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "request", "done")]
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}
    assert client.get("/api/moves").json()[0]["state"] == "done"
    assert _move(client, "m", "ssd").status_code == 409   # already there


def test_a_one_time_move_to_a_colder_tier_removes_the_hotter_copy(env):
    client, worker, _ = env
    art = _add("m", on=("ssd",), hot_since=utcnow())
    r = _move(client, art, "flash")
    assert r.json()["remove_hotter"] is True
    worker.tick()
    assert _jobs(client) == [("copy", "m", "flash", "request", "done"),
                             ("remove", "m", "ssd", "request", "done")]
    assert _copies(client, "m") == {"flash": "verified"}
    assert client.get("/api/moves").json()[0]["state"] == "done"


def test_an_mcp_request_waits_for_the_user(env):
    client, worker, _ = env
    _add("m")
    r = _move(client, "m", "ssd", source="mcp")
    assert r.json()["state"] == "pending"
    worker.tick()
    assert _jobs(client) == []
    assert client.post(f"/api/moves/{r.json()['id']}/approve").json()["state"] == "approved"
    worker.tick()
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}


def test_a_request_can_be_cancelled_and_a_newer_one_replaces_it(env):
    client, worker, _ = env
    _add("m")
    first = _move(client, "m", "ssd", source="mcp").json()["id"]
    second = _move(client, "m", "ssd", source="mcp").json()["id"]
    states = {m["id"]: m["state"] for m in client.get("/api/moves").json()}
    assert states == {first: "cancelled", second: "pending"}
    assert client.post(f"/api/moves/{second}/cancel").json()["state"] == "cancelled"
    assert client.post(f"/api/moves/{second}/approve").status_code == 409
    worker.tick()
    assert _jobs(client) == []


def test_cancelling_an_approved_request_withdraws_its_queued_job(tmp_path):
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="other",
                                   root=str(tmp_path / "ssd")),
                        TierConfig(name="flash", level=2, host="local",
                                   root=str(tmp_path / "flash"))])
    s.llm.enabled = False
    s.tiers[1].local_agent = True   # flash only: nothing works on ssd
    client, worker = TestClient(create_app(s)), Worker(s)
    _add("m")
    move = _move(client, "m", "ssd").json()["id"]
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "request", "queued")]   # no agent there
    client.post(f"/api/moves/{move}/cancel")
    # At once, not at the next worker pass (issue 106).
    assert _jobs(client) == [("copy", "m", "ssd", "request", "cancelled")]
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "request", "cancelled")]


def _job(job_id: int | None = None) -> TransferJob:
    with new_session() as session:
        q = select(TransferJob).order_by(TransferJob.id)
        job = session.get(TransferJob, job_id) if job_id else session.scalars(q).one()
        session.expunge(job)
        return job


def test_a_replaced_request_takes_its_queued_job_with_it(env):
    """Issue 106: the replacing request does not want the job, so it goes at once."""
    client, _, _ = env
    _add("m")
    first = _move(client, "m", "ssd").json()["id"]
    with new_session() as session:
        jobq.reconcile(session)
    assert _jobs(client) == [("copy", "m", "ssd", "request", "queued")]
    assert _move(client, "m", "flash", assign=True).json()["state"] == "done"
    assert client.get(f"/api/moves/{first}").json()["state"] == "cancelled"
    assert _jobs(client) == [("copy", "m", "ssd", "request", "cancelled")]
    assert _job().detail == "its move request was replaced by a newer request"


def test_a_replacing_request_that_wants_the_same_copy_keeps_its_job(env):
    """Issue 106's case: both requests ask for the same tier. The queued copy is the one the
    newer request needs, so it stays queued and carries the newer request's reason."""
    client, worker, _ = env
    _add("m")
    first = _move(client, "m", "ssd", source="api").json()["id"]
    with new_session() as session:
        jobq.reconcile(session)
    second = _move(client, "m", "ssd", source="agent").json()["id"]
    states = {m["id"]: m["state"] for m in client.get("/api/moves").json()}
    assert states == {first: "cancelled", second: "approved"}
    assert _jobs(client) == [("copy", "m", "ssd", "request", "queued")]
    assert _job().reason == "move requested by agent"
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "request", "done")]
    assert _status(client, second)["state"] == "done"


def test_a_cancelled_request_leaves_its_running_job_to_finish(env):
    client, _, _ = env
    _add("m")
    move = _move(client, "m", "ssd").json()["id"]
    with new_session() as session:
        jobq.reconcile(session)
        session.scalars(select(TransferJob)).one().state = JobState.running
        session.commit()
    client.post(f"/api/moves/{move}/cancel")
    assert _jobs(client) == [("copy", "m", "ssd", "request", "running")]


def test_requests_from_a_source_can_be_turned_off(env):
    client, _, _ = env
    _add("m")
    _set(client, requests={"ui": "auto", "api": "auto", "agent": "off", "mcp": "off"})
    r = _move(client, "m", "ssd", source="agent")
    assert r.status_code == 403 and "turned off" in r.json()["detail"]
    assert _move(client, "m", "ssd", source="api").status_code == 201


def test_requests_that_cannot_work_are_refused(env):
    client, _, _ = env
    art = _add("m")
    assert _move(client, "nope", "ssd").status_code == 404
    assert _move(client, "m", "nowhere").status_code == 404
    assert _move(client, "m", "archive").status_code == 422   # retiring needs an assignment
    flash = next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == "flash")
    client.patch(f"/api/catalog/artifacts/{art}", json={"assigned_tier_id": flash})
    r = _move(client, "m", "ssd")
    assert r.status_code == 409 and "assigned to flash" in r.json()["detail"]


def test_an_assign_request_sets_the_tier_assignment(env):
    client, worker, _ = env
    _add("m")
    r = _move(client, "m", "ssd", assign=True)
    assert r.json()["state"] == "done"
    worker.tick()
    art = next(a for a in client.get("/api/catalog/artifacts").json() if a["alias"] == "m")
    assert art["assigned_tier"] == "ssd"
    assert _jobs(client) == [("copy", "m", "ssd", "pinned", "done")]
    assert _move(client, "m", "ssd", assign=True).status_code == 409


def test_the_local_agent_can_ask_for_a_move(env):
    client, worker, _ = env
    _add("m")
    with new_session() as session:
        req = worker.agent.request_move(session, "m", "ssd", note="an engine asked for it")
        assert (req.source, req.state) == ("agent", "approved")
    worker.tick()
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}


# ------------------------------------------------------------------ following a request
def _status(client, move_id: int) -> dict:
    r = client.get(f"/api/moves/{move_id}")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_move_the_in_use_guard_stops_is_blocked_with_the_reason(env):
    client, worker, _ = env
    _set(client, idle="off")
    busy = _add("busy", on=("ssd", "flash"), size=6000, hot_since=LONG_AGO)
    with new_session() as session:
        session.add(Workload(name="chat", artifact_id=busy, engine="omlx"))
        session.commit()
    _add("new", size=6000)
    move = _move(client, "new", "ssd").json()["id"]
    worker.tick()
    st = _status(client, move)   # pressure proposes (the default): nothing is pushed out
    assert (st["state"], st["phase"], st["progress"]) == ("approved", "blocked", None)
    assert "not enough room on ssd" in st["reason"] and "pressure rule" in st["reason"]

    _set(client, pressure="auto")   # now a promotion may push out, but busy is in use
    worker.tick()
    st = _status(client, move)
    assert st["phase"] == "blocked" and "busy (in use)" in st["reason"]
    assert _jobs(client) == []   # nothing queued that could clear it
    assert client.get("/api/moves").json()[0]["phase"] == "blocked"   # the list says so too


def test_a_move_that_waits_only_for_a_queued_removal_waits_for_room(env):
    client, worker, _ = env
    _set(client, idle="off", pressure="auto")
    _add("old", on=("ssd", "flash"), size=6000, hot_since=LONG_AGO)
    _add("new", size=6000)
    r = _move(client, "new", "ssd").json()
    assert (r["phase"], r["reason"]) == ("queued", "waiting: the next worker pass queues its job")
    with new_session() as session:   # one pass queues the jobs; no agent has run them yet
        jobq.reconcile(session)
    assert sorted(_jobs(client)) == [("copy", "new", "ssd", "request", "queued"),
                                     ("remove", "old", "ssd", "pressure", "queued")]
    st = _status(client, r["id"])
    assert (st["phase"], st["reason"]) == ("waiting_room", "waiting: making room on ssd")
    worker.tick()
    st = _status(client, r["id"])
    assert (st["state"], st["phase"], st["reason"]) == ("done", "done", "on ssd")
    assert _copies(client, "old") == {"flash": "verified"}


def test_a_move_no_agent_can_run_waits_for_an_agent(tmp_path):
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="other",
                                   root=str(tmp_path / "ssd")),
                        TierConfig(name="flash", level=2, host="local",
                                   root=str(tmp_path / "flash"))])
    s.llm.enabled = False
    s.tiers[1].local_agent = True   # flash only: nothing works on ssd
    client, worker = TestClient(create_app(s)), Worker(s)
    _add("m")
    move = _move(client, "m", "ssd").json()["id"]
    worker.tick()
    st = _status(client, move)
    assert st["phase"] == "waiting_agent" and "no agent reads flash and writes ssd" in st["reason"]


def test_a_move_to_a_tier_no_agent_works_on_says_what_to_do(tmp_path):
    """Issue 108: with no agent for the ready tier, the move waits (no download is proposed:
    none could run there either) and its reason names the tier and the two ways out."""
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="local",
                                   root=str(tmp_path / "ssd")),
                        TierConfig(name="ready-a", level=2, host="local",
                                   root=str(tmp_path / "ready-a"))])
    s.llm.enabled = False
    s.tiers[0].local_agent = True   # nothing works on ready-a
    client, worker = TestClient(create_app(s)), Worker(s)
    _add("m", on=("ssd",))
    move = _move(client, "m", "ready-a").json()["id"]
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ready-a", "request", "queued")]
    st = _status(client, move)
    assert (st["phase"], st["reason"]) == ("waiting_agent", (
        "waiting: no agent reads ssd and writes ready-a: no agent works on ready-a, so "
        "choose an agent for ready-a on the Tiers page, or tick Local agent for ready-a if "
        "this service reaches it"))


def test_a_removal_on_a_tier_no_agent_works_on_says_what_to_do(tmp_path):
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="local",
                                   root=str(tmp_path / "ssd")),
                        TierConfig(name="flash", level=2, host="local",
                                   root=str(tmp_path / "flash"))])
    s.llm.enabled = False
    s.tiers[1].local_agent = True   # nothing works on ssd
    client, worker = TestClient(create_app(s)), Worker(s)
    _add("m", on=("ssd", "flash"))
    move = _move(client, "m", "flash").json()["id"]   # colder: removes the ssd copy
    worker.tick()
    assert _jobs(client) == [("remove", "m", "ssd", "request", "queued")]
    assert _status(client, move)["reason"] == (
        "waiting: no agent works on ssd: choose an agent for ssd on the Tiers page, or tick "
        "Local agent for ssd if this service reaches it")


def test_a_request_waiting_for_the_user_then_approved(env):
    client, worker, _ = env
    _add("m")
    move = _move(client, "m", "ssd", source="mcp").json()["id"]
    assert (_status(client, move)["phase"], _status(client, move)["reason"]) == (
        "pending", "waits for the user's approval")
    assert client.post(f"/api/moves/{move}/approve").json()["phase"] == "queued"
    worker.tick()
    assert _status(client, move)["phase"] == "done"
    assert client.get("/api/moves/999").status_code == 404


def test_a_running_copy_reports_its_progress_and_a_failed_one_the_error(env):
    client, _, _ = env
    _add("m", size=2048)
    move = _move(client, "m", "ssd").json()["id"]
    with new_session() as session:
        jobq.reconcile(session)
        job = session.scalars(select(TransferJob)).one()
        job.state, job.bytes_done, job.detail = JobState.running, 512, "copying"
        session.commit()
    st = _status(client, move)
    assert (st["phase"], st["progress"], st["reason"]) == ("running", 0.25, "copying")
    with new_session() as session:
        job = session.scalars(select(TransferJob)).one()
        job.state, job.detail = JobState.failed, "disk full"
        session.commit()
    st = _status(client, move)
    assert st["phase"] == "failed" and "disk full" in st["reason"] and st["progress"] is None


def test_a_retired_artifact_is_refused_and_an_approved_move_of_one_ends(env):
    client, worker, _ = env
    art = _add("m")
    move = _move(client, "m", "ssd", source="mcp").json()["id"]
    assert client.post(f"/api/moves/{move}/approve").status_code == 200
    with new_session() as session:   # retired behind the request's back, before a pass
        session.get(Artifact, art).assigned_tier = session.scalars(
            select(Tier).where(Tier.name == "archive")).one()
        session.commit()
    st = _status(client, move)
    assert st["phase"] == "blocked" and "was assigned to archive" in st["reason"]
    worker.tick()
    st = _status(client, move)
    assert (st["state"], st["phase"]) == ("cancelled", "cancelled") and st["reason"]
    r = _move(client, "m", "ssd")
    assert r.status_code == 409 and "assigned to archive" in r.json()["detail"]


# ------------------------------------------------------------------ MCP server
def _call(server, name: str, **args):
    result = asyncio.run(server.call_tool(name, args))
    assert not result.is_error, result
    if result.structured_content is not None:
        value = result.structured_content
        return value.get("result", value) if isinstance(value, dict) else value
    return json.loads(result.content[0].text)


def test_mcp_tools_list_and_request_moves_that_wait_for_approval(env):
    client, worker, _ = env
    _add("m")
    server = build(client)
    names = sorted(t.name for t in asyncio.run(server.list_tools()))
    assert {"list_models", "list_moves", "list_tiers", "report_usage",
            "request_move"} <= set(names)   # the full list: test_mcp_tools.py

    assert [t["name"] for t in _call(server, "list_tiers")] == ["ssd", "flash", "archive"]
    models = _call(server, "list_models", query="M")
    assert models[0]["alias"] == "m" and models[0]["copies"] == {"flash": "verified"}

    req = _call(server, "request_move", model="m", tier="ssd", reason="faster answers")
    assert (req["state"], req["source"], req["note"]) == ("pending", "mcp", "faster answers")
    worker.tick()
    assert _copies(client, "m") == {"flash": "verified"}   # a model cannot approve it
    assert _call(server, "list_moves")["requests"][0]["state"] == "pending"
    assert _call(server, "list_moves")["requests"][0]["phase"] == "pending"

    with pytest.raises(ToolError, match="404.*no artifact"):
        asyncio.run(server.call_tool("request_move", {"model": "nope", "tier": "ssd"}))
    # Usage reports from MCP clients are off by default (test_mcp.py has both modes).
    assert "turned off" in str(_call(server, "report_usage", model="m"))


# ------------------------------------------------------------------ shared folders
def _variant(alias: str, repo: str, files: dict[str, bytes], on: tuple[str, ...],
             revision: str = "a" * 40) -> int:
    """An artifact of `repo` with the given files and a verified copy on each tier in `on`."""
    with new_session() as session:
        art = Artifact(alias=alias, repo=repo, format="gguf", revision=revision,
                       total_bytes=sum(len(d) for d in files.values()))
        for path, data in files.items():
            art.files.append(ArtifactFile(path=path, size=len(data),
                                          sha256=hashlib.sha256(data).hexdigest()))
        for name in on:
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            for path, data in files.items():
                target = copy_dir(tier, art) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            session.add(Copy(artifact=art, tier=tier, path=str(copy_dir(tier, art)),
                             state=CopyState.verified, verified_at=utcnow()))
        session.commit()
        return art.id


def _tier_id(client, name: str) -> int:
    return next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == name)


def _assign(client, artifact: int, tier: str) -> None:
    r = client.patch(f"/api/catalog/artifacts/{artifact}",
                     json={"assigned_tier_id": _tier_id(client, tier)})
    assert r.status_code == 200, r.text


def test_removing_a_variant_keeps_files_another_variant_shares(env):
    client, worker, root = env
    projector = b"p" * 300
    q4 = _variant("q4", "org/m", {"m-Q4.gguf": b"4" * 900, "mmproj.gguf": projector},
                  on=("ssd", "flash"))
    _variant("q8", "org/m", {"m-Q8.gguf": b"8" * 1500, "mmproj.gguf": projector},
             on=("ssd", "flash"))
    _assign(client, q4, "flash")
    worker.tick()
    assert _copies(client, "q4") == {"flash": "verified"}
    folder = root / "ssd" / "hf" / "org" / "m"
    assert sorted(p.name for p in folder.iterdir()) == ["m-Q8.gguf", "mmproj.gguf"]
    assert (folder / "mmproj.gguf").read_bytes() == projector


# ------------------------------------------------------------------ in-use older revision
def test_a_copy_waits_while_the_older_revision_it_replaces_is_in_use(env):
    client, worker, root = env
    old = _variant("m", "org/m", {"model.safetensors": b"old" * 300}, on=("ssd",))
    with new_session() as session:   # take it out of "current" before the new revision
        session.get(Artifact, old).superseded_by_id = old
        session.commit()
    new = _variant("m", "org/m", {"model.safetensors": b"new" * 300}, on=("flash",),
                   revision="b" * 40)
    with new_session() as session:
        session.get(Artifact, old).superseded_by_id = new
        session.add(Workload(name="chat", artifact_id=old, engine="omlx"))
        session.commit()
    _assign(client, new, "ssd")
    worker.tick()
    job = client.get("/api/jobs").json()["jobs"][0]
    assert (job["op"], job["state"]) == ("copy", "queued") and "in use" in job["detail"]
    served = root / "ssd" / "hf" / "org" / "m" / "model.safetensors"
    assert served.read_bytes() == b"old" * 300

    with new_session() as session:
        session.delete(session.scalars(select(Workload)).one())
        session.commit()
    worker.tick()
    assert client.get("/api/jobs").json()["jobs"][0]["state"] == "done"
    assert served.read_bytes() == b"new" * 300


# ------------------------------------------------------------------ interrupted copy
def test_an_interrupted_copy_job_can_be_retried(env):
    client, worker, root = env
    art = _add("m")
    _move(client, "m", "ssd")
    with new_session() as session:   # the service stops mid-copy
        jobq.reconcile(session)
        job = session.scalars(select(TransferJob)).one()
        job.state = JobState.running
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        folder = copy_dir(ssd, session.get(Artifact, art))
        tmp = root / "ssd" / ".modelharbor-staging" / f"job{job.id}"   # download staging
        tmp.mkdir(parents=True)
        (tmp / "model.safetensors").write_bytes(b"half")
        session.add(Copy(artifact_id=art, tier_id=ssd.id, path=str(folder),
                         state=CopyState.transferring))
        session.commit()
        job_id = job.id
        assert jobq.fail_interrupted(session) == 1
    assert _copies(client, "m") == {"flash": "verified"}
    worker.tick()   # a failed job is not retried on its own, but its leftovers are cleared
    assert not tmp.parent.exists() and not folder.exists()
    assert client.post(f"/api/jobs/{job_id}/retry").status_code == 200
    worker.tick()
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}


def test_a_copy_left_transferring_with_no_job_is_repaired(env):
    client, worker, _ = env
    art = _add("m")
    with new_session() as session:
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(Copy(artifact_id=art, tier_id=ssd.id, path="", state=CopyState.transferring))
        session.commit()
    worker.tick()
    assert _copies(client, "m") == {"flash": "verified"}


# ------------------------------------------------------------------ evictions and approval
def test_evictions_for_a_proposed_promotion_wait_for_its_approval(env):
    client, worker, _ = env
    _set(client, demand="propose", pressure="auto", idle="off")
    _add("old", on=("ssd", "flash"), size=6000, hot_since=LONG_AGO)
    _add("new", size=6000)
    client.post("/api/usage", json={"artifact": "new"})
    worker.tick()
    assert sorted(_jobs(client)) == [("copy", "new", "ssd", "demand", "proposed"),
                                     ("remove", "old", "ssd", "pressure", "proposed")]
    assert _copies(client, "old") == {"ssd": "verified", "flash": "verified"}

    copy = next(j["id"] for j in client.get("/api/jobs").json()["jobs"] if j["op"] == "copy")
    assert client.post(f"/api/jobs/{copy}/approve").status_code == 200
    worker.tick()
    assert _copies(client, "new") == {"ssd": "verified", "flash": "verified"}
    assert _copies(client, "old") == {"flash": "verified"}


def test_dismissing_a_promotion_withdraws_its_evictions(env):
    client, worker, _ = env
    _set(client, demand="propose", pressure="auto", idle="off")
    _add("old", on=("ssd", "flash"), size=6000, hot_since=LONG_AGO)
    _add("new", size=6000)
    client.post("/api/usage", json={"artifact": "new"})
    worker.tick()
    copy = next(j["id"] for j in client.get("/api/jobs").json()["jobs"] if j["op"] == "copy")
    client.post(f"/api/jobs/{copy}/cancel")
    worker.tick()
    assert sorted(j[-1] for j in _jobs(client)) == ["cancelled", "cancelled"]
    assert _copies(client, "old") == {"ssd": "verified", "flash": "verified"}


# ------------------------------------------------------------------ requests and authority
def test_a_pending_request_does_not_cancel_an_approved_move(env):
    client, worker, _ = env
    _add("m")
    mine = _move(client, "m", "ssd").json()["id"]
    theirs = _move(client, "m", "ssd", source="mcp").json()["id"]
    states = {m["id"]: m["state"] for m in client.get("/api/moves").json()}
    assert states == {mine: "approved", theirs: "pending"}
    worker.tick()
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}


def test_approving_a_pending_request_replaces_the_approved_one(env):
    client, _, _ = env
    _add("m")
    mine = _move(client, "m", "ssd").json()["id"]
    theirs = _move(client, "m", "ssd", source="mcp").json()["id"]
    assert client.post(f"/api/moves/{theirs}/approve").json()["state"] == "approved"
    states = {m["id"]: m["state"] for m in client.get("/api/moves").json()}
    assert states == {mine: "cancelled", theirs: "approved"}


def test_a_job_claimed_while_its_request_is_cancelled_keeps_running(env, monkeypatch):
    """Review of PR 165: an agent claims the job after the request's jobs were read and
    before they are withdrawn. The withdrawal is conditional on `queued`, so the claim wins
    and the job is left to finish."""
    from sqlalchemy import update
    from sqlalchemy.orm import object_session

    from modelharbor.tiers import moves

    client, _, _ = env
    _add("m")
    move = _move(client, "m", "ssd").json()["id"]
    with new_session() as session:
        jobq.reconcile(session)
    needs = moves._needs

    def claimed_meanwhile(new, job):
        # What dispatch.claim does, on the row only: this session's job still reads queued.
        session = object_session(job)
        session.execute(update(TransferJob).where(TransferJob.id == job.id)
                        .values(state=JobState.running, claim_id="c1")
                        .execution_options(synchronize_session=False))
        return needs(new, job)

    monkeypatch.setattr(moves, "_needs", claimed_meanwhile)
    assert client.post(f"/api/moves/{move}/cancel").json()["state"] == "cancelled"
    assert _jobs(client) == [("copy", "m", "ssd", "request", "running")]
    job = _job()
    assert (job.claim_id, job.detail) == ("c1", None)
