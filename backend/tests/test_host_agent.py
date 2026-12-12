"""Host agents end to end: the service's agent routes and the real agent loop, over the
test client, on temp folders. The agent's tier paths differ from the service's tier roots,
as they do on a real host (docs/host-agent.md, "Tier paths belong to the agent")."""

from __future__ import annotations

import datetime as dt
import hashlib
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from modelharbor.agent import executor
from modelharbor.agent.client import ServiceClient
from modelharbor.agent.config import AgentConfig, TierPath
from modelharbor.agent.runner import Agent as HostAgent
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers import dispatch

FILES = {"model.safetensors": b"w" * 4096, "sub/config.json": b"{}"}


@pytest.fixture
def world(tmp_path):
    s = Settings(
        database_url=f"sqlite:///{(tmp_path / 't.db').as_posix()}",
        tiers=[TierConfig(name="ssd", level=1, role="serving", host="ai-01",
                          root="/Users/x/AI/models", budget_gb=1),
               TierConfig(name="flash", level=2, role="ready", host="nas",
                          root="/volume1/models", budget_gb=1)],
    )
    s.llm.enabled = False
    client = TestClient(create_app(s))
    roots = {"ssd": tmp_path / "host" / "ssd", "flash": tmp_path / "host" / "flash"}
    for r in roots.values():
        r.mkdir(parents=True)
    return client, s, roots


def _tier_id(client, name):
    return next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == name)


def _add_agent(client, name="ai-01", tiers=("ssd", "flash")) -> tuple[int, str]:
    r = client.post("/api/agents", json={"name": name})
    assert r.status_code == 201, r.text
    agent_id, token = r.json()["agent"]["id"], r.json()["token"]
    for t in tiers:
        r = client.patch(f"/api/tiers/{_tier_id(client, t)}", json={"agent_id": agent_id})
        assert r.status_code == 200, r.text
    return agent_id, token


def _host(client, token, roots, execute=True, name="ai-01", read_only=(),
          access_s=1800.0) -> HostAgent:
    cfg = AgentConfig(service="http://testserver", name=name,
                      tiers={n: TierPath(p, read_only=n in read_only)
                             for n, p in roots.items()})
    agent = HostAgent(cfg, ServiceClient("http://testserver", token, http=client),
                      execute=execute, access_s=access_s)
    agent.poll_s = 0
    return agent


def _markers(client, token, roots):
    info = ServiceClient("http://testserver", token, http=client).tiers(list(roots))["tiers"]
    for name, root in roots.items():
        executor.write_marker(root, info[name]["marker_id"], name)


def _artifact(roots, on="flash", alias="m") -> int:
    """An artifact with a verified copy on `on`, its files under the agent's path."""
    with new_session() as session:
        from modelharbor.catalog.models import Tier
        tier = session.scalars(select(Tier).where(Tier.name == on)).one()
        art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision="a" * 40,
                       total_bytes=sum(len(b) for b in FILES.values()))
        for path, data in FILES.items():
            art.files.append(ArtifactFile(path=path, size=len(data),
                                          sha256=hashlib.sha256(data).hexdigest()))
            target = roots[on] / "hf/org" / alias / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        session.add(Copy(artifact=art, tier=tier, path=f"hf/org/{alias}",
                         state=CopyState.verified))
        session.commit()
        return art.id


def _assign(client, art, tier):
    r = client.patch(f"/api/catalog/artifacts/{art}",
                     json={"assigned_tier_id": _tier_id(client, tier)})
    assert r.status_code == 200, r.text


def _jobs(client):
    return [(j["op"], j["tier"], j["state"], j["agent"])
            for j in reversed(client.get("/api/jobs").json()["jobs"])]


def _copies(client, alias="m"):
    art = next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)
    return {c["tier"]: c["state"] for c in art["copies"]}


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------ end to end
def test_a_host_agent_runs_a_copy_job_end_to_end(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    tiers = client.get("/api/agents").json()["agents"][0]["tiers"]
    assert all(t["reached"] for t in tiers)

    art = _artifact(roots)
    _assign(client, art, "ssd")
    job = client.get("/api/jobs").json()["jobs"][0]
    assert job["has_agent"] is True and job["waits_for"] is None

    assert agent.once() is True
    assert _jobs(client) == [("copy", "ssd", "done", "ai-01")]
    assert _copies(client) == {"flash": "verified", "ssd": "verified"}
    assert (roots["ssd"] / "hf/org/m/sub/config.json").read_bytes() == b"{}"
    assert agent.once() is False  # nothing left


def test_a_dry_run_claims_nothing(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots, execute=False)
    agent.hello()
    _assign(client, _artifact(roots), "ssd")
    assert agent.once() is False
    assert _jobs(client)[0][2] == "queued"
    assert not (roots["ssd"] / "hf").exists()


def test_without_its_marker_a_tier_is_not_reached_and_the_job_waits(world):
    client, _, roots = world
    _, token = _add_agent(client)
    agent = _host(client, token, roots)
    agent.hello()
    tiers = {t["tier"]: t for t in client.get("/api/agents").json()["agents"][0]["tiers"]}
    assert not tiers["ssd"]["reached"] and "init-tier" in tiers["ssd"]["why"]
    _assign(client, _artifact(roots), "ssd")
    job = client.get("/api/jobs").json()["jobs"][0]
    assert job["agent"] is None and job["waits_for"].startswith(
        "waiting: no agent reads flash and writes ssd: ai-01 does not reach flash")
    assert agent.once() is False


def test_a_wrong_marker_is_not_reached(world):
    client, _, roots = world
    _, token = _add_agent(client)
    executor.write_marker(roots["ssd"], "not-the-id", "ssd")
    _host(client, token, roots).hello()
    tiers = {t["tier"]: t for t in client.get("/api/agents").json()["agents"][0]["tiers"]}
    assert tiers["ssd"]["why"] == "the folder holds another tier's marker"


# ------------------------------------------------------------------ the ping
def test_the_ping_makes_an_agent_active_and_health_counts_it(world):
    client, _, roots = world
    _, token = _add_agent(client)
    assert client.get("/api/agents").json()["agents"][0]["status"] == "never connected"
    assert client.get("/api/health").json()["agents"] == {
        "active": 0, "inactive": 0, "never_connected": 1}
    r = client.post("/api/agent/ping", json={"state": "idle"}, headers=_auth(token))
    assert r.status_code == 200 and r.json()["hello"] is True  # it has not said hello
    assert client.get("/api/agents").json()["agents"][0]["status"] == "active"
    assert client.get("/api/health").json()["agents"] == {
        "active": 1, "inactive": 0, "never_connected": 0}


def test_an_agent_that_stops_pinging_becomes_inactive(world):
    client, settings, roots = world
    _, token = _add_agent(client)
    client.post("/api/agent/ping", json={}, headers=_auth(token))
    later = utcnow() + dt.timedelta(seconds=4 * settings.agents.ping_interval_s)
    with new_session() as session:
        dispatch.expire(session, settings, later)
        agent = session.scalars(select(Agent)).one()
        assert agent.active is False and agent.changed == later


def test_unknown_and_revoked_tokens_are_refused(world):
    client, _, _ = world
    agent_id, token = _add_agent(client)
    assert client.post("/api/agent/ping", json={}, headers=_auth("x" * 40)).status_code == 401
    assert client.post(f"/api/agents/{agent_id}/revoke").status_code == 200
    assert client.post("/api/agent/ping", json={}, headers=_auth(token)).status_code == 401


def test_an_old_protocol_is_told_to_upgrade(world):
    client, settings, _ = world
    settings.agents.min_protocol = 2
    _, token = _add_agent(client)
    r = client.post("/api/agent/hello", json={"protocol": 1}, headers=_auth(token))
    assert r.status_code == 426 and r.json()["min_protocol"] == 2
    assert client.get("/api/agents").json()["agents"][0]["needs_upgrade"] is True


# ------------------------------------------------------------------ claims
def _claimed(client, token, roots):
    _markers(client, token, roots)
    _host(client, token, roots).hello()
    _assign(client, _artifact(roots), "ssd")
    r = client.post("/api/agent/jobs/claim", json={"cleaned": []}, headers=_auth(token))
    assert r.status_code == 200, r.text
    return r.json()["spec"]


def test_claim_needs_hello_and_gives_nothing_twice(world):
    client, _, roots = world
    _, token = _add_agent(client)
    assert client.post("/api/agent/jobs/claim", json={},
                       headers=_auth(token)).status_code == 409
    spec = _claimed(client, token, roots)
    assert spec["op"] == "copy" and spec["dest"] == {"tier": "ssd", "dir": "hf/org/m"}
    assert spec["staging"].endswith(f"job{spec['job']}-{spec['claim']}")
    assert client.post("/api/agent/jobs/claim", json={},
                       headers=_auth(token)).status_code == 204


def test_a_finish_with_an_old_claim_is_refused(world):
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                    json={"claim": "deadbeef", "result": {"status": "done"}})
    assert r.status_code == 409


def test_cancel_reaches_the_agent_through_progress_and_ping(world):
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    assert client.post(f"/api/jobs/{spec['job']}/cancel").status_code == 200
    assert _jobs(client)[0][2] == "cancelling"
    r = client.post(f"/api/agent/jobs/{spec['job']}/progress", headers=_auth(token),
                    json={"claim": spec["claim"], "bytes_done": 10})
    assert r.json() == {"cancel": True}
    r = client.post("/api/agent/ping", headers=_auth(token),
                    json={"state": "running", "job": spec["job"], "claim": spec["claim"]})
    assert r.json()["cancel"] is True
    client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                json={"claim": spec["claim"], "result": {"status": "cancelled"}})
    assert _jobs(client)[0][2] == "cancelled"
    assert "ssd" not in _copies(client)


def test_a_released_job_backs_off_before_it_is_handed_out_again(world):
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                json={"claim": spec["claim"],
                      "result": {"status": "released", "reason": "not enough free space"}})
    job = client.get("/api/jobs").json()["jobs"][0]
    assert job["state"] == "queued" and "free space" in job["detail"]
    assert client.post("/api/agent/jobs/claim", json={},
                       headers=_auth(token)).status_code == 204
    with new_session() as session:
        row = session.get(TransferJob, spec["job"])
        assert row.releases == 1 and row.not_before is not None
        row.not_before = utcnow() - dt.timedelta(seconds=1)
        session.commit()
    r = client.post("/api/agent/jobs/claim", json={}, headers=_auth(token))
    assert r.status_code == 200 and r.json()["spec"]["claim"] != spec["claim"]


def test_an_expired_lease_unconfirms_and_a_late_finish_is_accepted(world):
    client, settings, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    with new_session() as session:
        expired = dispatch.expire(session, settings,
                                  utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1))
    assert expired == [spec["job"]]
    assert _jobs(client)[0][2] == "failed"
    assert _copies(client)["ssd"] == "partial"
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                    json={"claim": spec["claim"], "result": {"status": "done"}})
    assert r.status_code == 200 and r.json()["state"] == "done"
    assert _copies(client)["ssd"] == "verified"


def test_the_ping_extends_the_lease(world):
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    with new_session() as session:
        before = session.get(TransferJob, spec["job"]).lease_until
    client.post("/api/agent/ping", headers=_auth(token),
                json={"state": "running", "job": spec["job"], "claim": spec["claim"]})
    with new_session() as session:
        assert session.get(TransferJob, spec["job"]).lease_until >= before


def test_a_restarted_agent_releases_the_jobs_it_no_longer_runs(world):
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    r = client.post("/api/agent/hello", headers=_auth(token), json={"running": []})
    assert r.json()["released"] == [spec["job"]]
    assert _jobs(client)[0][2] == "queued"
    with new_session() as session:
        assert session.get(TransferJob, spec["job"]).claim_id is None


def test_two_agents_do_not_both_get_a_job(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _, other = _add_agent(client, name="other", tiers=())
    _claimed(client, token, roots)
    _host(client, other, roots).hello()
    assert client.post("/api/agent/jobs/claim", json={},
                       headers=_auth(other)).status_code == 204


def test_staging_on_the_cleanup_list_is_deleted_and_confirmed(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    with new_session() as session:
        from modelharbor.catalog.models import StagingCleanup, Tier
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(StagingCleanup(tier_id=tier.id, folder=".modelharbor-staging/job9-ab12"))
        session.commit()
    leftover = roots["ssd"] / ".modelharbor-staging/job9-ab12"
    leftover.mkdir(parents=True)
    (leftover / "part").write_bytes(b"x")
    agent = _host(client, token, roots)
    out = agent.hello()
    assert out["cleanup"] and not leftover.exists()
    agent.hello()  # reports what it cleaned
    with new_session() as session:
        from modelharbor.catalog.models import StagingCleanup
        assert session.scalars(select(StagingCleanup)).all() == []


def test_the_local_agent_falls_back_while_the_host_agent_is_inactive(world, tmp_path):
    client, settings, roots = world
    agent_id, _ = _add_agent(client, tiers=("ssd",))
    sid = _tier_id(client, "ssd")
    assert client.patch(f"/api/tiers/{sid}", json={"local_agent": True}).status_code == 200
    tier = next(t for t in client.get("/api/tiers").json() if t["name"] == "ssd")
    assert tier["agent"] == "ai-01" and tier["has_agent"] is True  # the fallback works it
    with new_session() as session:
        from modelharbor.catalog.models import Tier
        row = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        assert dispatch.local_may(row, settings)
        agent = session.get(Agent, agent_id)
        agent.last_ping = utcnow()
        session.commit()
        session.refresh(row)
        assert not dispatch.local_may(row, settings)  # its own agent is connected


def test_removing_an_agent_a_tier_chooses_is_refused(world):
    client, _, _ = world
    agent_id, _ = _add_agent(client, tiers=("ssd",))
    r = client.delete(f"/api/agents/{agent_id}")
    assert r.status_code == 409
    client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}", json={"clear_agent": True})
    assert client.delete(f"/api/agents/{agent_id}").status_code == 204


def test_admin_token_guards_agent_management(world, monkeypatch):
    client, _, _ = world
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", "a" * 32)
    assert client.post("/api/agents", json={"name": "x"}).status_code == 401
    r = client.post("/api/agents", json={"name": "x"}, headers={"X-Admin-Token": "a" * 32})
    assert r.status_code == 201


# ------------------------------------------------------------------ engines and usage
def test_engine_reports_mark_a_model_loaded_and_count_its_use(world):
    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    report = {"engines": [{"name": "llama", "type": "llama-server", "models": [
        {"model": "m", "tier": "ssd", "dir": "hf/org/m", "loaded": True, "busy": False,
         "requests": 3, "tokens_in": 10, "tokens_out": 20}]}], "interval_s": 15}
    r = client.post("/api/agent/engines", json=report, headers=_auth(token))
    assert r.status_code == 204, r.text
    a = next(x for x in client.get("/api/catalog/artifacts").json() if x["id"] == art)
    assert a["loaded_on"] == ["llama"] and a["requests_30d"] == 3 and a["last_used"]
    usage = client.get(f"/api/catalog/artifacts/{art}/usage").json()
    assert sum(usage["by_hour"]) == 3 and usage["seconds_loaded"] == 15
    engines = client.get("/api/agents").json()["agents"][0]["engines"]
    assert engines == [{"engine": "llama", "model": "m", "artifact": "m", "loaded": True,
                        "busy": False}]

    # A loaded model is in use: assigning it colder keeps its serving copy.
    with new_session() as session:
        from modelharbor.tiers.state import in_use_ids
        assert art in in_use_ids(session)


def test_an_unreachable_engine_keeps_its_last_report(world):
    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    loaded = {"name": "llama", "type": "llama-server", "models": [
        {"model": "m", "tier": "ssd", "dir": "hf/org/m", "loaded": True}]}
    client.post("/api/agent/engines", json={"engines": [loaded]}, headers=_auth(token))
    client.post("/api/agent/engines", headers=_auth(token),
                json={"engines": [{"name": "llama", "type": "llama-server",
                                   "reachable": False}]})
    a = next(x for x in client.get("/api/catalog/artifacts").json() if x["id"] == art)
    assert a["loaded_on"] == ["llama"]


# ------------------------------------------------------------------ the agent package
def test_the_agent_package_loads_no_database_or_web_code():
    code = ("import sys, modelharbor.agent.cli, modelharbor.agent.runner, "
            "modelharbor.agent.executor; "
            "print([m for m in ('sqlalchemy', 'fastapi') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True)
    assert out.stdout.strip() == "[]"


def test_plain_http_to_another_host_is_refused(tmp_path):
    from modelharbor.agent.config import ConfigError, load_config

    p = tmp_path / "agent.yml"
    p.write_text("service: http://harbor.example.lan:8765\nname: a\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)
    p.write_text("service: http://127.0.0.1:8765\nname: a\ntiers:\n  ssd: /x\n",
                 encoding="utf-8")
    assert load_config(p).roots == {"ssd": Path("/x")}


def test_the_token_file_holds_the_token_and_other_secrets(tmp_path, monkeypatch):
    from modelharbor.agent.config import load_secrets

    f = tmp_path / "agent.env"
    f.write_text("MODELHARBOR_AGENT_TOKEN=tok123\nHF_TOKEN=hf_x\n", encoding="utf-8")
    monkeypatch.delenv("MODELHARBOR_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setenv("MODELHARBOR_AGENT_TOKEN_FILE", str(f))
    s = load_secrets()
    assert s.token == "tok123" and s.origin == str(f)
    import os
    assert os.environ["HF_TOKEN"] == "hf_x"


def test_an_expired_lease_unconfirms_an_older_revision_replaced_in_place(world):
    client, settings, roots = world
    _, token = _add_agent(client)
    old = _artifact(roots, on="ssd")
    new = _artifact(roots, on="flash", alias="m2")
    with new_session() as session:
        # m2 is the newer revision of m: same alias and repo, same file names.
        a_old, a_new = session.get(Artifact, old), session.get(Artifact, new)
        a_old.superseded_by_id = a_new.id
        session.flush()
        a_new.alias, a_new.repo, a_new.revision = "m", "org/m", "b" * 40
        a_new.copies[0].path = "hf/org/m"
        session.commit()
    (roots["flash"] / "hf/org/m2").rename(roots["flash"] / "hf/org/m")
    _markers(client, token, roots)
    _host(client, token, roots).hello()
    _assign(client, new, "ssd")
    r = client.post("/api/agent/jobs/claim", json={}, headers=_auth(token))
    assert r.status_code == 200, r.text
    with new_session() as session:
        dispatch.expire(session, settings,
                        utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1))
        states = {c.artifact_id: c.state for c in session.scalars(
            select(Copy).where(Copy.tier.has(name="ssd")))}
    assert states[old] == CopyState.partial  # its files may hold new bytes now


def test_a_lost_claim_answer_makes_the_agent_say_hello_again(world):
    from modelharbor.agent.client import Unreachable

    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)  # claimed, but the agent never saw the answer
    agent = _host(client, token, roots)
    agent.hello()

    def lost(cleaned):
        raise Unreachable("ReadTimeout")
    agent.client.claim = lost
    with pytest.raises(Unreachable):
        agent.once()
    assert agent.need_hello.is_set()
    agent.client = ServiceClient("http://testserver", token, http=client)
    agent.once()  # hello first: the claim it is not running is released
    with new_session() as session:
        job = session.get(TransferJob, spec["job"])
        assert job.claim_id != spec["claim"]


# ------------------------------------------------------------------ read and write checks
def _reported(client, agent="ai-01") -> dict[str, dict]:
    a = next(x for x in client.get("/api/agents").json()["agents"] if x["name"] == agent)
    return {t["tier"]: t for t in a["tiers"]}


def _tiers(client) -> dict[str, dict]:
    return {t["name"]: t for t in client.get("/api/tiers").json()}


def _deny(monkeypatch, check: str, folders) -> None:
    """Make the read check (`read_root`) or the write check (`write_probe`) fail in these
    folders, as the operating system would for an account without the permission."""
    from modelharbor.agent import runner

    real = getattr(runner, check)
    denied = {Path(f) for f in folders}

    def fake(root, *args):
        if Path(root) in denied:
            raise PermissionError(13, "Permission denied")
        return real(root, *args)
    monkeypatch.setattr(runner, check, fake)


def _wait(client) -> str | None:
    return client.get("/api/jobs").json()["jobs"][0]["waits_for"]


def test_checks_are_reported_in_hello_and_on_the_schedule(world, monkeypatch):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    leftover = roots["ssd"] / ".modelharbor-probe-ai-01"
    leftover.write_bytes(b"from a run that stopped half-way")
    agent = _host(client, token, roots)
    agent.hello()
    t = _reported(client)
    assert (t["ssd"]["read"], t["ssd"]["write"], t["ssd"]["error"]) == (True, True, None)
    assert t["ssd"]["checked"] and t["flash"]["write"] is True
    assert not leftover.exists()  # the leftover probe was replaced, then deleted
    assert sorted(p.name for p in roots["ssd"].iterdir()) == [".modelharbor-tier"]

    _deny(monkeypatch, "write_probe", [roots["ssd"]])
    assert agent.report_access() is False  # nothing due within the interval
    assert _reported(client)["ssd"]["write"] is True
    agent.access_s = 0  # the interval has passed
    assert agent.report_access() is True
    t = _reported(client)
    assert t["ssd"]["write"] is False and t["ssd"]["error"] == "Write failed: Permission denied"
    assert t["flash"]["error"] is None


def test_the_write_probe_names_the_step_and_reason(tmp_path):
    from modelharbor.agent.runner import check_access

    out = check_access(tmp_path / "no-such-folder", ".modelharbor-probe-x")
    assert out["read"] is False and out["write"] is False
    assert "(create the probe file)" in out["write_why"]


PROBE = ".modelharbor-probe-x"


def test_a_leftover_regular_probe_is_replaced_and_removed(tmp_path):
    from modelharbor.agent.runner import write_probe

    (tmp_path / PROBE).write_bytes(b"left by a check that stopped")
    write_probe(tmp_path, PROBE)
    assert list(tmp_path.iterdir()) == []


def test_a_symlink_at_the_probe_name_never_changes_its_target(tmp_path):
    from modelharbor.agent.runner import write_probe

    outside = tmp_path / "elsewhere" / "model.gguf"
    outside.parent.mkdir()
    outside.write_bytes(b"weights")
    root = tmp_path / "tier"
    root.mkdir()
    try:
        (root / PROBE).symlink_to(outside)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"this platform cannot create a symlink here: {e}")
    write_probe(root, PROBE)
    assert outside.read_bytes() == b"weights"
    assert list(root.iterdir()) == []  # the link was removed, then the probe


def test_a_hard_link_at_the_probe_name_never_changes_the_file(tmp_path):
    import os

    from modelharbor.agent.runner import write_probe

    model = tmp_path / "hf" / "org" / "m" / "model.gguf"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"weights")
    try:
        os.link(model, tmp_path / PROBE)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"this filesystem cannot create a hard link: {e}")
    write_probe(tmp_path, PROBE)
    assert model.read_bytes() == b"weights"
    assert not (tmp_path / PROBE).exists()


def test_a_folder_at_the_probe_name_fails_the_write_check(tmp_path):
    from modelharbor.agent.runner import check_access

    (tmp_path / PROBE).mkdir()
    (tmp_path / PROBE / "keep").write_bytes(b"x")
    out = check_access(tmp_path, PROBE)
    assert out["read"] is True and out["write"] is False
    assert "folder is in the way" in out["write_why"]
    assert (tmp_path / PROBE / "keep").read_bytes() == b"x"


def test_a_dry_run_writes_no_probe_and_reports_write_not_checked(world, monkeypatch):
    from modelharbor.agent import runner

    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)

    def no_writes(*_a):
        raise AssertionError("a dry run must not write a probe")
    monkeypatch.setattr(runner, "write_probe", no_writes)
    agent = _host(client, token, roots, execute=False, access_s=0)
    agent.hello()
    agent.report_access()
    t = _reported(client)
    assert t["ssd"]["read"] is True and t["ssd"]["write"] is None
    assert "dry run" in t["ssd"]["write_why"] and t["ssd"]["error"] is None
    _assign(client, _artifact(roots), "ssd")
    assert _wait(client) is None  # not checked holds nothing back, as for protocol 1
    assert _tiers(client)["ssd"]["has_agent"] is True


def test_a_failed_write_check_blocks_jobs_that_write_there(world, monkeypatch):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    _deny(monkeypatch, "write_probe", [roots["ssd"]])
    agent = _host(client, token, roots)
    agent.hello()
    _assign(client, _artifact(roots), "ssd")
    assert _wait(client) == ("waiting: no agent reads flash and writes ssd: "
                             "ai-01 cannot write ssd (Permission denied)")
    assert agent.once() is False and _jobs(client)[0][2] == "queued"
    tiers = _tiers(client)
    assert tiers["ssd"]["access_error"] == "Write failed: Permission denied"
    assert tiers["ssd"]["has_agent"] is False and tiers["flash"]["has_agent"] is True

    monkeypatch.undo()  # the permission is granted: the next scheduled check sees it
    agent.access_s = 0
    agent.report_access()
    assert _wait(client) is None
    assert agent.once() is True and _copies(client)["ssd"] == "verified"


def test_a_failed_read_check_blocks_jobs_that_read_there(world, monkeypatch):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    _deny(monkeypatch, "read_root", [roots["flash"]])
    agent = _host(client, token, roots)
    agent.hello()
    t = _reported(client)
    assert t["flash"]["read"] is False and t["flash"]["error"] == "Read failed: Permission denied"
    assert t["flash"]["why"] == "cannot read the tier root: Permission denied"
    _assign(client, _artifact(roots), "ssd")
    assert "ai-01 does not reach flash (cannot read the tier root: Permission denied)" in (
        _wait(client))
    assert agent.once() is False


def test_a_read_only_tier_is_never_written_but_is_read_for_a_copy(world):
    """The inference host's model folder, mapped read-only on the download host's agent
    (issue 33): the copy out of the serving tier runs there."""
    client, _, roots = world
    _, ai = _add_agent(client, tiers=("ssd",))
    ws_id, ws = _add_agent(client, name="workstation", tiers=("flash",))
    _markers(client, ai, roots)
    _host(client, ai, {"ssd": roots["ssd"]}).hello()
    workstation = _host(client, ws, roots, name="workstation", read_only=("ssd",))
    workstation.hello()
    t = _reported(client, "workstation")
    assert t["ssd"]["read"] is True and t["ssd"]["write"] is None
    assert t["ssd"]["read_only"] is True and t["ssd"]["error"] is None  # expected
    assert not list(roots["ssd"].glob(".modelharbor-probe-*"))

    _assign(client, _artifact(roots, on="ssd"), "flash")  # assigned colder
    assert _jobs(client)[0][:2] == ("copy", "flash")
    assert workstation.once() is True
    assert _jobs(client)[0] == ("copy", "flash", "done", "workstation")
    assert _copies(client)["flash"] == "verified"

    # Made the agent of the serving tier too, it still gets no job that writes there.
    client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}", json={"agent_id": ws_id})
    _assign(client, _artifact(roots, on="flash", alias="n"), "ssd")
    job = next(j for j in client.get("/api/jobs").json()["jobs"] if j["artifact"] == "n")
    assert job["waits_for"] == ("waiting: no agent reads flash and writes ssd: "
                                "workstation has ssd read-only")
    assert _tiers(client)["ssd"]["has_agent"] is False
    assert _tiers(client)["ssd"]["access_error"] == "read-only for this agent (agent.yml)"
    assert workstation.once() is False


def test_checks_are_suspended_on_the_tiers_of_a_running_job(world, monkeypatch):
    from modelharbor.agent import runner
    from modelharbor.agent.spec import JobSpec, Place

    client, _, roots = world
    _, token = _add_agent(client)
    agent = _host(client, token, roots, access_s=0)
    checked: list[str] = []
    real = runner.check_access
    monkeypatch.setattr(runner, "check_access",
                        lambda root, *a, **k: checked.append(Path(root).name)
                        or real(root, *a, **k))
    agent.job = JobSpec(job=1, claim="c", op="copy", dest=Place("ssd", "hf/o/m"), files=[],
                        source=Place("flash", "hf/o/m"))
    assert agent.run_checks() == [] and checked == []
    agent.job = JobSpec(job=2, claim="c", op="remove", dest=Place("ssd", "hf/o/m"), files=[])
    assert agent.run_checks() == ["flash"]
    agent.job = None  # the job ended: its tiers are checked again
    assert sorted(agent.run_checks()) == ["flash", "ssd"]


def test_the_wait_says_which_tier_to_map_when_nobody_can_copy_out_of_serving(world):
    client, _, roots = world
    _, ai = _add_agent(client, tiers=("ssd",))
    _, ws = _add_agent(client, name="workstation", tiers=("flash",))
    _markers(client, ai, roots)
    _host(client, ai, {"ssd": roots["ssd"]}).hello()
    _host(client, ws, {"flash": roots["flash"]}, name="workstation").hello()
    _assign(client, _artifact(roots, on="ssd"), "flash")
    assert _wait(client) == (
        "waiting: no agent reads ssd and writes flash: "
        "workstation does not have ssd in its agent.yml; "
        "ai-01 does not have flash in its agent.yml; "
        "map the serving tier ssd on workstation's agent (`read_only: true` is enough)")


def test_a_protocol_1_agent_without_checks_is_not_blocked(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    info = ServiceClient("http://testserver", token, http=client).tiers(list(roots))["tiers"]
    tiers = {n: {"path": str(p), "present": True, "marker": info[n]["marker_id"]}
             for n, p in roots.items()}
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": 1, "tiers": tiers})
    assert r.status_code == 200
    t = _reported(client)
    assert t["ssd"]["reached"] and t["ssd"]["read"] is None and t["ssd"]["checked"] is None
    _assign(client, _artifact(roots), "ssd")
    assert _wait(client) is None


def test_the_local_agent_checks_its_tiers(world, tmp_path, monkeypatch):
    from modelharbor.agent.local import LocalAgent
    from modelharbor.catalog.models import Tier

    client, settings, _ = world
    local = {"ssd": tmp_path / "svc" / "ssd", "flash": tmp_path / "svc" / "flash"}
    for name, root in local.items():
        root.mkdir(parents=True)
        r = client.patch(f"/api/tiers/{_tier_id(client, name)}",
                         json={"root": str(root), "local_agent": True})
        assert r.status_code == 200, r.text
    agent = LocalAgent(settings=settings, access_s=1800)
    with new_session() as session:
        assert sorted(agent.check_access(session)) == ["flash", "ssd"]
        assert agent.check_access(session) == []  # not due again within the interval
    rows = {t["tier"]: t for t in client.get("/api/agents").json()["local"]["tiers"]}
    assert rows["ssd"]["read"] is True and rows["ssd"]["write"] is True
    assert not list(local["ssd"].glob(".modelharbor-probe-*"))

    _deny(monkeypatch, "write_probe", [local["ssd"]])
    with new_session() as session:
        agent.check_access(session, force=True)
    tiers = _tiers(client)
    assert tiers["ssd"]["access_error"] == "local agent: Write failed: Permission denied"
    assert tiers["ssd"]["has_agent"] is False
    rows = {t["tier"]: t for t in client.get("/api/agents").json()["local"]["tiers"]}
    assert rows["ssd"]["error"] == "Write failed: Permission denied"
    _assign(client, _artifact({"flash": local["flash"]}), "ssd")
    assert _wait(client) == ("waiting: no agent reads flash and writes ssd: the local agent "
                             "cannot write ssd (Write failed: Permission denied)")
    with new_session() as session:
        assert agent.next_job(session) is None

    # A new root is checked afresh.
    client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}", json={"root": str(tmp_path)})
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        assert tier.local_access is None
