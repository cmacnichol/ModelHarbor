"""Host agents end to end: the service's agent routes and the real agent loop, over the
test client, on temp folders. The agent's tier paths differ from the service's tier roots,
as they do on a real host (docs/host-agent.md, "Tier paths belong to the agent")."""

from __future__ import annotations

import datetime as dt
import hashlib
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from databases import database_url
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
    EngineProfile,
    EngineState,
    Scan,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers import dispatch

FILES = {"model.safetensors": b"w" * 4096, "config.json": b"{}", "sub/config.json": b"{}"}


@pytest.fixture
def world(tmp_path):
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name="ssd", level=1, role="serving", host="ai-01",
                          root="/Users/x/AI/models", budget_gb=1),
               TierConfig(name="flash", level=2, role="ready", host="nas",
                          root="/volume1/models", budget_gb=1)],
    )
    s.llm.enabled = False
    client = TestClient(create_app(s))
    # The model folders on the host: each tier's root there joined with its folder,
    # `models` (split from the seeded roots, as at the upgrade).
    roots = {"ssd": tmp_path / "host" / "ssd" / "models",
             "flash": tmp_path / "host" / "flash" / "models"}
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
    """An agent whose model folders are `roots`: its agent.yml names their parents, the
    tiers' roots, and the service adds the folder (protocol 5)."""
    cfg = AgentConfig(service="http://testserver", name=name,
                      tiers={n: TierPath(p.parent, read_only=n in read_only)
                             for n, p in roots.items()})
    agent = HostAgent(cfg, ServiceClient("http://testserver", token, http=client),
                      execute=execute, access_s=access_s)
    agent.poll_s = 0
    return agent


def _markers(client, token, roots):
    info = ServiceClient("http://testserver", token, http=client).tiers(list(roots))["tiers"]
    for name, root in roots.items():
        executor.write_marker(root, info[name]["marker_id"], name)


def _artifact(roots, on="flash", alias="m", files=FILES) -> int:
    """An artifact with a verified copy on `on`, its files under the agent's path."""
    with new_session() as session:
        from modelharbor.catalog.models import Tier
        tier = session.scalars(select(Tier).where(Tier.name == on)).one()
        art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision="a" * 40,
                       total_bytes=sum(len(b) for b in files.values()))
        for path, data in files.items():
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


@pytest.fixture
def mlx_copy(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.cfg.engines = [{"name": "mlx", "type": "omlx", "url": "http://testserver"}]
    agent.hello()
    agent.client.engines([{"name": "mlx", "type": "omlx", "url": "http://testserver",
                           "models": []}], 15)
    _assign(client, _artifact(roots), "ssd")
    assert agent.once()
    engine = client.get("/api/engines").json()["hosts"][0]["engines"][0]
    assert engine["pending_refresh"]
    return client, agent, engine["pending_refresh"]


@pytest.mark.parametrize("destination", ["ssd", "flash"])
def test_omlx_ignores_failed_serving_and_successful_ready_copies(world, destination):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.cfg.engines = [{"name": "mlx", "type": "omlx", "url": "http://testserver"}]
    agent.hello()
    agent.client.engines([dict(agent.cfg.engines[0], models=[])], 15)
    source = "flash" if destination == "ssd" else "ssd"
    art = _artifact(roots, on=source)
    if destination == "ssd":
        (roots[source] / "hf/org/m/model.safetensors").write_bytes(b"bad")
    _assign(client, art, destination)
    assert agent.once()
    assert _jobs(client)[0][2] == ("failed" if destination == "ssd" else "done")
    assert agent.client.claim_refresh("mlx", "http://testserver") is None


class OmlxInventory:
    def __init__(self) -> None:
        self.inventory: list[dict] | None = []
        self.reloads: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == "/admin/api/models":
            if self.inventory is None:
                return httpx.Response(503)
            return httpx.Response(200, json={"models": self.inventory})
        if req.url.path == "/admin/api/activity":
            return httpx.Response(200, json={"active_models": {"models": []}})
        if req.url.path == "/admin/api/reload":
            self.reloads.append(req.method)
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)


@pytest.fixture
def omlx():
    return OmlxInventory()


def test_omlx_checks_discovery_after_reload_without_reloading_again(mlx_copy, world, omlx):
    client, agent, _ = mlx_copy
    _, _, roots = world

    def engine():
        return client.get("/api/engines").json()["hosts"][0]["engines"][0]

    with httpx.Client(transport=httpx.MockTransport(omlx)) as http:
        agent.poll_engines(http)
        assert omlx.reloads == ["POST"]
        assert engine()["pending_refresh"] is None
        assert engine()["undiscovered"] == ["hf/org/m"]
        omlx.inventory.append({"id": "different-name", "loaded": False,
                               "model_path": str(roots["ssd"] / "hf/org/m")})
        agent.poll_engines(http)
        assert engine()["undiscovered"] == []
        agent.client.engines([{"name": "mlx", "type": "omlx", "url": "http://offline",
                               "reachable": False}], 15)
        assert engine()["pending_refresh"]
        agent.poll_engines(http)  # the previously confirmed endpoint returns
        assert engine()["undiscovered"] == []
        assert omlx.reloads == ["POST"]


def test_omlx_discovery_counts_a_build_folder_inside_the_library_folder(mlx_copy, world, omlx):
    # Issue 249: a build keeps its folder inside hf/<owner>/<repo>, so an engine that lists
    # it names that folder, one level below the copy's.
    client, agent, _ = mlx_copy
    _, _, roots = world

    def engine():
        return client.get("/api/engines").json()["hosts"][0]["engines"][0]

    with httpx.Client(transport=httpx.MockTransport(omlx)) as http:
        agent.poll_engines(http)
        assert engine()["undiscovered"] == ["hf/org/m"]
        omlx.inventory.append({"id": "other", "loaded": False,
                               "model_path": str(roots["ssd"] / "hf/org/m-other/mlx-8bit")})
        agent.poll_engines(http)
        assert engine()["undiscovered"] == ["hf/org/m"]
        omlx.inventory.append({"id": "m-8bit", "loaded": False,
                               "model_path": str(roots["ssd"] / "hf/org/m/mlx-8bit")})
        agent.poll_engines(http)
        agent.poll_engines(http)
        assert engine()["undiscovered"] == []


def test_omlx_coalesces_copies_and_backs_off_on_missing_inventory(mlx_copy, world, omlx):
    client, agent, _ = mlx_copy
    _, _, roots = world
    _assign(client, _artifact(roots, alias="second"), "ssd")
    assert agent.once()

    def poll():
        agent.poll_engines(http)
        return client.get("/api/engines").json()["hosts"][0]["engines"][0]

    with httpx.Client(transport=httpx.MockTransport(omlx)) as http:
        omlx.inventory = None
        assert poll()["pending_refresh"]  # offline
        assert not omlx.reloads
        omlx.inventory = []
        assert poll()["undiscovered"] == ["hf/org/m", "hf/org/second"]
        omlx.inventory = None
        assert poll()["undiscovered"] == ["hf/org/m", "hf/org/second"]
        omlx.inventory = [{"id": "second", "model_path": str(roots["ssd"] / "hf/org/second")},
                          {"id": "m", "model_path": str(roots["flash"] / "hf/org/m")}]
        assert poll()["undiscovered"] == ["hf/org/m"]
        assert poll()["undiscovered"] == ["hf/org/m"]
        assert poll()["undiscovered"] == ["hf/org/m"]
        omlx.inventory[1]["model_path"] = str(roots["ssd"] / "hf/org/m")
        assert poll()["undiscovered"] == ["hf/org/m"]  # one poll skipped after two misses
        assert poll()["undiscovered"] == []
        assert omlx.reloads == ["POST"]


# An image model with each part in a folder of its own, and a build in its own folder.
PARTS = {"model_index.json": b"{}", "transformer/config.json": b"{}",
         "vae/model.safetensors": b"w" * 16}
BUILD = {"mlx-8bit/config.json": b"{}", "mlx-8bit/model.safetensors": b"w" * 16}


@pytest.mark.parametrize("files,waits", [(PARTS, False), (BUILD, True)])
def test_omlx_waits_only_for_builds_it_can_list(mlx_copy, world, omlx, files, waits):
    # Issue 386: oMLX takes a folder for a model only when it holds a config.json.
    client, agent, _ = mlx_copy
    _, _, roots = world
    _assign(client, _artifact(roots, alias="second", files=files), "ssd")
    assert agent.once()
    omlx.inventory = _listed(roots, "m")
    with httpx.Client(transport=httpx.MockTransport(omlx)) as http:
        agent.poll_engines(http)   # reloads
        agent.poll_engines(http)   # the report after it
    assert _mlx(client)["undiscovered"] == (["hf/org/second"] if waits else [])


def test_local_omlx_confirms_only_its_own_inventory(mlx_copy, world, omlx):
    from modelharbor.agent.local import Worker
    from modelharbor.config import EngineConfig

    client, _, _ = mlx_copy
    _, settings, roots = world
    settings.local_roots["ssd"] = str(roots["ssd"].parent)
    assert client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}",
                        json={"local_agent": True}).status_code == 200
    settings.engines = [EngineConfig(name="local-mlx", type="omlx", url="http://localhost")]
    settings.agents.engine_interval_s = 0
    worker = Worker(settings)
    with httpx.Client(transport=httpx.MockTransport(omlx)) as http, new_session() as session:
        worker.watch_engines(session, http)
        assert client.get("/api/engines").json()["hosts"][0]["engines"][0]["undiscovered"]
        omlx.inventory = [{"id": "m", "loaded": False,
                           "model_path": str(roots["ssd"] / "hf/org/m")}]
        worker.watch_engines(session, http)
        local, host = client.get("/api/engines").json()["hosts"]
        assert local["engines"][0]["undiscovered"] == []
        assert host["engines"][0]["pending_refresh"]
        assert omlx.reloads == ["POST"]


def test_omlx_refresh_waits_for_a_fresh_idle_check(mlx_copy):
    client, agent, _ = mlx_copy
    loaded = [False, True, False, False]
    calls = []

    def endpoint(req):
        if req.url.path == "/admin/api/models":
            return httpx.Response(200, json={"models": [{"id": "chat",
                                                          "loaded": loaded.pop(0)}]})
        if req.url.path == "/admin/api/activity":
            return httpx.Response(200, json={"active_models": {"models": []}})
        if req.url.path == "/admin/api/reload":
            calls.append(req.method)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(endpoint)) as http:
        agent.poll_engines(http)
        assert calls == []  # a model loaded after the ordinary report
        agent.poll_engines(http)
    assert calls == ["POST"]
    assert not client.get("/api/engines").json()["hosts"][0]["engines"][0]["pending_refresh"]


def test_omlx_refresh_requires_explicit_single_use_approval_for_a_loaded_engine(mlx_copy):
    client, agent, pending = mlx_copy
    path = "/api/engines/refresh"
    assert client.post(path, json=pending).status_code == 422
    confirm = {**pending, "confirm_unload": True}
    assert client.post(path, json={**confirm, "change": "old"}).status_code == 409
    assert client.post(path, json=confirm).status_code == 204
    calls = []

    def endpoint(req):
        if req.url.path == "/admin/api/models":
            return httpx.Response(200, json={"models": [{"id": "chat", "loaded": True}]})
        if req.url.path == "/admin/api/activity":
            return httpx.Response(200, json={"active_models": {"models": []}})
        if req.url.path == "/admin/api/reload":
            calls.append(req.method)
            return httpx.Response(503)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(endpoint)) as http:
        agent.poll_engines(http)
        agent.poll_engines(http)
    assert calls == ["POST"]   # the failed explicit attempt did not grant a second unload
    engine = client.get("/api/engines").json()["hosts"][0]["engines"][0]
    assert engine["pending_refresh"] and not engine["pending_refresh"]["approved"]


def _once_with_engines_idle(agent, monkeypatch) -> bool:
    """One pass whose fresh read finds every engine answering with nothing loaded: a silent
    one would hold the removal (issue 295)."""
    from modelharbor.agent import engines

    with monkeypatch.context() as patch:
        patch.setattr(engines, "read_all", lambda listed, *_, **__: [
            {**e, "reachable": True, "models": []} for e in listed])
        return agent.once()


def test_local_omlx_defers_on_uncertain_status_then_reloads_after_removal(mlx_copy,
                                                                          monkeypatch):
    from modelharbor.agent.local import Worker
    from modelharbor.config import EngineConfig

    client, agent, _ = mlx_copy
    s = client.app.state.settings
    s.engines = [EngineConfig(name="local-mlx", type="omlx", url="http://localhost")]
    s.agents.engine_interval_s = 0
    worker = Worker(s)
    calls = []
    models = {"models": [{"id": "m"}]}
    activity = {"active_models": {"models": []}}

    def endpoint(req):
        if req.url.path == "/admin/api/models":
            return httpx.Response(200, json=models)
        if req.url.path == "/admin/api/activity":
            return httpx.Response(200, json=activity)
        if req.url.path == "/admin/api/reload":
            calls.append(req.method)
            return httpx.Response(204)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(endpoint)) as http, new_session() as session:
        worker.watch_engines(session, http)
        models["models"] = [{"id": "m", "loaded": False}]
        activity["active_models"]["models"] = [{"id": "other", "is_loading": True}]
        worker.watch_engines(session, http)
        assert calls == []
        activity["active_models"]["models"] = []
        models["models"][0].update(active_requests=0, waiting_requests=1)
        worker.watch_engines(session, http)
        assert calls == []
        assert client.get("/api/engines").json()["hosts"][0]["engines"][0]["pending_refresh"]
        models["models"][0]["waiting_requests"] = 0
        worker.watch_engines(session, http)
        worker.watch_engines(session, http)
        assert calls == ["POST"]
        artifact = client.get("/api/catalog/artifacts").json()[0]
        _assign(client, artifact["id"], "flash")
        assert _once_with_engines_idle(agent, monkeypatch)
        assert _copies(client) == {"flash": "verified"}
        worker.watch_engines(session, http)
        assert calls == ["POST", "POST"]
        assert client.get("/api/engines").json()["hosts"][0]["engines"][0]["undiscovered"] == []


def test_refresh_approval_is_scoped_to_the_endpoint_and_observed_change(mlx_copy,
                                                                        monkeypatch):
    client, agent, pending = mlx_copy
    approve = {**pending, "confirm_unload": True}
    assert client.post("/api/engines/refresh", json=approve).status_code == 204
    url = "http://testserver"
    assert agent.client.claim_refresh("mlx", "http://another") is None
    task = agent.client.claim_refresh("mlx", url)
    assert task["immediate"]
    assert agent.client.claim_refresh("mlx", url) is None
    art = client.get("/api/catalog/artifacts").json()[0]
    _assign(client, art["id"], "flash")
    assert _once_with_engines_idle(agent, monkeypatch)
    agent.client.finish_refresh(task["claim"], task["change"], True)
    assert client.post("/api/engines/refresh", json=approve).status_code == 409
    next_task = agent.client.claim_refresh("mlx", url)
    assert next_task["change"] != task["change"] and not next_task["immediate"]


# ------------------------------------------------------------------ oMLX behind Berth
BERTH = {"name": "berth", "type": "berth", "url": "http://127.0.0.1:8767",
         "key_env": "BERTH_TEST_TOKEN"}


def _behind(agent, door: str | None = "berth") -> None:
    """The agent restarted with its oMLX entry behind `door`, or behind none."""
    agent.cfg.engines = [{"name": "mlx", "type": "omlx", "url": "http://testserver",
                          **({"front_door": door} if door else {})},
                         *([BERTH] if door else [])]
    agent.hello()


def _mlx(client) -> dict:
    return next(e for h in client.get("/api/engines").json()["hosts"]
                for e in h["engines"] if e["type"] == "omlx")


def _listed(roots, *names: str) -> list[dict]:
    return [{"id": n, "loaded": False, "model_path": str(roots["ssd"] / "hf/org" / n)}
            for n in names]


@pytest.mark.parametrize("answers", [True, False])
def test_an_omlx_behind_berth_is_never_refreshed(mlx_copy, world, omlx, monkeypatch, answers):
    client, agent, pending = mlx_copy
    _, _, roots = world
    monkeypatch.setenv("BERTH_TEST_TOKEN", "test-hook")
    _behind(agent)
    assert _mlx(client)["pending_refresh"] is None   # by its agent's list, before any report

    def endpoint(req):
        if answers and req.url.path == "/v1/state":
            return httpx.Response(200, json={"workloads": [], "loaded": [], "loading": []})
        return omlx(req)

    with httpx.Client(transport=httpx.MockTransport(endpoint)) as http:
        agent.poll_engines(http)
        door = next(e for e in client.get("/api/engines").json()["hosts"][0]["engines"]
                    if e["name"] == "berth")
        assert door["status"] == ("reachable" if answers else "not reachable")
        # A copy no request has needed yet: named, and no fault.
        engine = _mlx(client)
        assert engine["pending_refresh"] is None and engine["undiscovered"] == []
        assert engine["unlisted"] == ["hf/org/m"]
        r = client.post("/api/engines/refresh", json={**pending, "confirm_unload": True})
        assert r.status_code == 409 and "behind the front door berth" in r.json()["detail"]
        _assign(client, _artifact(roots, alias="second"), "ssd")
        assert agent.once()
        for _ in range(3):
            agent.poll_engines(http)
        assert _mlx(client)["unlisted"] == ["hf/org/m", "hf/org/second"]
        # Berth had oMLX rescan: the next report shows it, however many came before.
        omlx.inventory = _listed(roots, "second")
        agent.poll_engines(http)
        assert _mlx(client)["unlisted"] == ["hf/org/m"]
        omlx.inventory = None   # not answering is not "no longer listed"
        agent.poll_engines(http)
        assert _mlx(client)["unlisted"] == ["hf/org/m"]
        omlx.inventory = _listed(roots, "second", "m")
        agent.poll_engines(http)
    engine = _mlx(client)
    assert engine["unlisted"] == engine["undiscovered"] == []
    assert engine["pending_refresh"] is None
    assert omlx.reloads == []


def test_an_approval_from_before_the_front_door_is_not_carried_out(mlx_copy, world, omlx):
    client, agent, pending = mlx_copy
    _, _, roots = world
    confirm = {**pending, "confirm_unload": True}
    assert client.post("/api/engines/refresh", json=confirm).status_code == 204
    _behind(agent)
    assert agent.client.claim_refresh("mlx", "http://testserver") is None
    omlx.inventory = [{**_listed(roots, "m")[0], "loaded": True}]
    with httpx.Client(transport=httpx.MockTransport(omlx)) as http:
        agent.poll_engines(http)
        _behind(agent, None)   # taken out within the minute the approval lasts
        agent.poll_engines(http)
        engine = _mlx(client)
        assert engine["pending_refresh"] and not engine["pending_refresh"]["approved"]
        assert omlx.reloads == []


def test_an_older_agent_is_given_no_refresh_behind_a_front_door(mlx_copy):
    """It lists `front_door:` as it is in its agent.yml, never reports it, and asks."""
    client, agent, _ = mlx_copy
    _behind(agent)
    report = {"name": "mlx", "type": "omlx", "url": "http://testserver", "models": []}
    for _ in range(2):
        agent.client.engines([report], 15)
        assert agent.client.claim_refresh("mlx", "http://testserver") is None
    # And an agent whose list the service has not read again since: its report says it.
    agent.cfg.engines = [{"name": "mlx", "type": "omlx", "url": "http://testserver"}]
    agent.hello()
    agent.client.engines([{**report, "front_door": "berth"}], 15)
    assert agent.client.claim_refresh("mlx", "http://testserver") is None
    assert _mlx(client)["pending_refresh"] is None
    agent.client.engines([report], 15)
    assert agent.client.claim_refresh("mlx", "http://testserver")


def test_an_agent_refuses_a_refresh_behind_a_front_door_from_an_older_service(
        mlx_copy, omlx, monkeypatch):
    from modelharbor.agent import engines as engine_io

    _, agent, _ = mlx_copy
    _behind(agent)
    asked = []
    monkeypatch.setattr(agent.client, "claim_refresh", lambda *a: asked.append(a) or {
        "claim": "c", "change": "v", "immediate": True})
    with httpx.Client(transport=httpx.MockTransport(omlx)) as http:
        agent.poll_engines(http)
        assert asked == []
        entry = engine_io.Engine.from_dict(agent.cfg.engines[0])
        assert not engine_io.refresh_omlx(entry, immediate=True, http=http)
        assert not engine_io.refresh_omlx(entry, immediate=False, http=http)
    assert omlx.reloads == []


def test_changes_made_behind_berth_are_one_refresh_once_it_is_taken_out(mlx_copy, world, omlx):
    client, agent, _ = mlx_copy
    _, _, roots = world
    _behind(agent)
    omlx.inventory = _listed(roots, "m")
    with httpx.Client(transport=httpx.MockTransport(omlx)) as http:
        agent.poll_engines(http)
        for alias in ("second", "third"):
            _assign(client, _artifact(roots, alias=alias), "ssd")
            assert agent.once()
        agent.poll_engines(http)
        assert _mlx(client)["unlisted"] == ["hf/org/second", "hf/org/third"]
        _behind(agent, None)
        omlx.inventory[0]["loaded"] = True
        agent.poll_engines(http)
        engine = _mlx(client)
        assert engine["pending_refresh"] and engine["unlisted"] == []
        assert omlx.reloads == []   # as for any oMLX: not while a model is loaded
        omlx.inventory = []
        agent.poll_engines(http)
        assert omlx.reloads == ["POST"]
        # What was seen behind Berth does not count for this refresh.
        assert _mlx(client)["undiscovered"] == ["hf/org/m", "hf/org/second", "hf/org/third"]
        omlx.inventory = _listed(roots, "m", "second", "third")
        agent.poll_engines(http)
        agent.poll_engines(http)
    assert _mlx(client)["undiscovered"] == []
    assert omlx.reloads == ["POST"]


def test_a_time_behind_berth_without_changes_needs_no_refresh(mlx_copy, world, omlx):
    client, agent, _ = mlx_copy
    _, _, roots = world
    with httpx.Client(transport=httpx.MockTransport(omlx)) as http:
        agent.poll_engines(http)
        omlx.inventory = _listed(roots, "m")
        agent.poll_engines(http)
        assert omlx.reloads == ["POST"]
        _behind(agent)
        agent.poll_engines(http)
        _behind(agent, None)
        agent.poll_engines(http)
    engine = _mlx(client)
    assert engine["pending_refresh"] is None and engine["undiscovered"] == []
    assert omlx.reloads == ["POST"]


def test_the_local_agent_never_refreshes_an_omlx_behind_berth(mlx_copy, world, omlx):
    from modelharbor.agent.local import Worker
    from modelharbor.config import EngineConfig

    client, _, _ = mlx_copy
    _, settings, roots = world
    settings.local_roots["ssd"] = str(roots["ssd"].parent)
    assert client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}",
                        json={"local_agent": True}).status_code == 200
    alone = EngineConfig(name="local-mlx", type="omlx", url="http://localhost")
    settings.agents.engine_interval_s = 0
    worker = Worker(settings)

    def local():
        return client.get("/api/engines").json()["hosts"][0]["engines"][0]

    def confirm():
        return client.post("/api/engines/refresh",
                           json={**pending, "confirm_unload": True}).status_code

    with httpx.Client(transport=httpx.MockTransport(omlx)) as http, new_session() as session:
        settings.engines = [alone]
        omlx.inventory = [{**_listed(roots, "m")[0], "loaded": True}]
        worker.watch_engines(session, http)
        pending = local()["pending_refresh"]
        assert confirm() == 204
        # harbor.yml changed; a name that is no Berth there keeps the refresh off all the same.
        settings.engines = [alone.model_copy(update={"front_door": "berth"})]
        assert local()["pending_refresh"] is None and confirm() == 409   # before any pass
        omlx.inventory = []
        worker.watch_engines(session, http)
        assert local()["unlisted"] == ["hf/org/m"] and confirm() == 409
        omlx.inventory = _listed(roots, "m")
        worker.watch_engines(session, http)
        assert local()["unlisted"] == local()["undiscovered"] == []
        assert omlx.reloads == []
        settings.engines = [alone]
        worker.watch_engines(session, http)
        assert omlx.reloads == ["POST"]   # taken out again: the change is still owed one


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


def test_a_protocol_4_agent_is_refused_and_counts_as_not_connected(world, tmp_path):
    """Protocol 5 (tier folders): an older agent reads a tier's root as its model folder,
    so the service refuses it (426), keeps nothing it reported, and does not count it as
    connected: its tiers' jobs wait with the reason, or go to the local agent."""
    client, settings, roots = world
    settings.agents.min_protocol = 2        # a lower setting does not lower the minimum
    _, token = _add_agent(client)
    _markers(client, token, roots)
    info = ServiceClient("http://testserver", token, http=client).tiers(list(roots))["tiers"]
    tiers = {n: {"path": str(p), "present": True, "marker": info[n]["marker_id"]}
             for n, p in roots.items()}
    r = client.post("/api/agent/hello", json={"protocol": 4, "tiers": tiers},
                    headers=_auth(token))
    assert r.status_code == 426 and r.json()["min_protocol"] == 5
    assert "speaks protocol 4; the service needs 5" in r.json()["detail"]
    out = client.get("/api/agents").json()["agents"][0]
    assert out["needs_upgrade"] is True and out["tiers"] == []
    assert client.post("/api/agent/ping", json={}, headers=_auth(token)).status_code == 200
    assert client.post("/api/agent/jobs/claim", json={}, headers=_auth(token)).status_code == 426
    _assign(client, _artifact(roots), "ssd")
    assert _wait(client) == ("waiting: no agent reads flash and writes ssd: ai-01 speaks "
                             "protocol 4; the service needs 5 or later: upgrade it")
    assert _tiers(client)["ssd"]["agent_warning"] == (
        "ai-01 speaks protocol 4; the service needs 5 or later: upgrade it")


# Every agent route but hello and ping, with a body it would take from a current agent.
REFUSED_BELOW_5 = {
    ("POST", "/api/agent/access"): {"tiers": {}},
    ("GET", "/api/agent/tiers"): None,
    ("GET", "/api/agent/aliases"): None,
    ("GET", "/api/agent/read-test"): None,
    ("GET", "/api/agent/jobs/next"): None,
    ("POST", "/api/agent/jobs/claim"): {},
    ("POST", "/api/agent/scans/claim"): None,
    ("POST", "/api/agent/scans/{scan_id}/progress"): {"claim": "c"},
    ("POST", "/api/agent/scans/{scan_id}/report"): {"claim": "c", "page": 0, "final": True},
    ("POST", "/api/agent/jobs/{job_id}/progress"): {"claim": "c", "bytes_done": 1},
    ("POST", "/api/agent/jobs/{job_id}/finish"): {"claim": "c", "result": {"status": "done"}},
    ("POST", "/api/agent/engines/refresh"): {"name": "mlx", "url": "http://testserver"},
    ("POST", "/api/agent/engines/refreshed"): {"claim": "c", "change": "v", "ok": True},
    ("POST", "/api/agent/engines"): {"engines": []},
    ("POST", "/api/agent/views/claim"): {},
    ("POST", "/api/agent/views/report"): {"claim": "c"},
    ("POST", "/api/agent/ready"): {"artifact": "m"},
    ("GET", "/api/agent/ready"): None,
    ("GET", "/api/agent/serving/inventory"): None,
    ("POST", "/api/agent/serving/prepare"): {"alias": "m", "draft": None,
                                             "request_id": "r"},
}


def test_an_agent_below_protocol_5_is_refused_on_every_route_but_hello_and_ping(world):
    """Issue 153: nothing an agent below protocol 5 reports is kept. Its engine report was
    kept, so the in-use guard took its word for a loaded model."""
    from modelharbor.api import agent as agent_api
    from modelharbor.catalog.models import UsageHour
    client, _, roots = world
    routes = {(m, r.path) for r in agent_api.router.routes for m in r.methods}
    assert routes - set(REFUSED_BELOW_5) == {("POST", "/api/agent/hello"),
                                             ("POST", "/api/agent/ping")}
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    assert client.post("/api/agent/hello", json={"protocol": 4},
                       headers=_auth(token)).status_code == 426
    for (method, path), body in REFUSED_BELOW_5.items():
        url = path.replace("{scan_id}", "1").replace("{job_id}", "1")
        r = client.request(method, url, json=body, headers=_auth(token),
                           params={"artifact": "m", "name": "m", "tier": "ssd"}
                           if method == "GET" else None)
        assert r.status_code == 426, (method, path, r.status_code, r.text)
        assert r.json()["min_protocol"] == 5
        assert "speaks protocol 4; the service needs 5" in r.json()["detail"]

    report = {"engines": [{"name": "llama-old", "type": "llama-server", "models": [
        {"model": "m", "tier": "ssd", "dir": "hf/org/m", "loaded": True,
         "requests": 3, "tokens_in": 10, "tokens_out": 20}]}]}
    assert client.post("/api/agent/engines", json=report,
                       headers=_auth(token)).status_code == 426
    assert client.get("/api/agents").json()["agents"][0]["engines"] == []
    a = next(x for x in client.get("/api/catalog/artifacts").json() if x["id"] == art)
    assert not a["loaded_on"] and not a["requests_30d"]
    with new_session() as session:
        from modelharbor.tiers.state import in_use_ids
        assert art not in in_use_ids(session)
        assert not session.scalars(select(EngineState)).all()
        assert not session.scalars(select(EngineProfile)).all()
        assert not session.scalars(select(UsageHour)).all()

    # The ping still shows it alive (the Agents page asks to upgrade it); after an upgraded
    # agent's hello every route takes it again.
    assert client.post("/api/agent/ping", json={}, headers=_auth(token)).status_code == 200
    assert client.post("/api/agent/hello", json={"protocol": 5},
                       headers=_auth(token)).status_code == 200
    assert client.post("/api/agent/engines", json=report,
                       headers=_auth(token)).status_code == 204


def test_engine_reports_of_an_agent_refused_later_count_for_nothing(world):
    """Issue 153, maintainer decision 2026-12-14: an agent that reported engines at protocol
    5 and then says hello at 4 is refused; its stored reports are kept but ignored while it
    is refused, so they neither mark a model in use nor block its removal. Its next report
    after an accepted hello counts as usual."""
    from modelharbor.tiers.state import in_use_ids
    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    # Its agent.yml lists the engine: a hello names the engines it watches (issue 178).
    listed = [{"name": "llama", "type": "llama-server"}]
    assert client.post("/api/agent/hello", json={"protocol": 5, "engines": listed},
                       headers=_auth(token)).status_code == 200
    report = {"engines": [{"name": "llama", "type": "llama-server", "models": [
        {"model": "m", "tier": "ssd", "dir": "hf/org/m", "loaded": True, "requests": 3}]}]}
    assert client.post("/api/agent/engines", json=report,
                       headers=_auth(token)).status_code == 204
    with new_session() as session:
        assert art in in_use_ids(session)

    # A refused hello keeps nothing it says, the engines it lists included: it drops none.
    assert client.post("/api/agent/hello", json={"protocol": 4, "engines": []},
                       headers=_auth(token)).status_code == 426
    with new_session() as session:
        assert art not in in_use_ids(session)
        assert session.scalars(select(EngineState)).all()       # kept, not deleted
        assert session.scalars(select(EngineProfile)).all()
    a = next(x for x in client.get("/api/catalog/artifacts").json() if x["id"] == art)
    assert not a["loaded_on"] and not a["in_use"]
    assert client.get("/api/agents").json()["agents"][0]["engines"] == []
    host = client.get("/api/engines").json()["hosts"][0]
    assert [e["status"] for e in host["engines"]] == ["needs upgrade"]
    r = client.get(f"/api/catalog/artifacts/{art}/removal")
    assert r.status_code == 200 and r.json()["refusals"] == [], r.text

    # Upgraded, still listing the engine: its stored report counts again until its next
    # report replaces it.
    assert client.post("/api/agent/hello", json={"protocol": 5, "engines": listed},
                       headers=_auth(token)).status_code == 200
    with new_session() as session:
        assert art in in_use_ids(session)
    assert client.get("/api/engines").json()["hosts"][0]["engines"][0]["status"] == "reachable"

    # An accepted hello that no longer lists it drops its report (issue 178).
    assert client.post("/api/agent/hello", json={"protocol": 5, "engines": []},
                       headers=_auth(token)).status_code == 200
    with new_session() as session:
        assert art not in in_use_ids(session)
        assert not session.scalars(select(EngineState)).all()


def test_a_ping_from_an_agent_below_protocol_5_extends_no_lease(world):
    """It can no longer report the job's result, so its ping must not keep the job running
    past its lease."""
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    soon = utcnow() + dt.timedelta(seconds=5)
    with new_session() as session:
        session.get(TransferJob, spec["job"]).lease_until = soon
        session.commit()
        before = session.get(TransferJob, spec["job"]).lease_until
    assert client.post("/api/agent/hello", json={"protocol": 4},
                       headers=_auth(token)).status_code == 426
    r = client.post("/api/agent/ping", headers=_auth(token),
                    json={"state": "running", "job": spec["job"], "claim": spec["claim"]})
    assert r.status_code == 200
    with new_session() as session:
        assert session.get(TransferJob, spec["job"]).lease_until == before


def test_a_hello_with_a_long_version_and_os_is_stored_cut_to_size(world):
    """PostgreSQL refuses a value longer than its column, where SQLite kept it."""
    client, _, _ = world
    _, token = _add_agent(client, tiers=())
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": 5, "version": "1." + "9" * 60, "os": "x" * 300})
    assert r.status_code == 200
    with new_session() as session:
        agent = session.scalars(select(Agent)).one()
        assert (len(agent.version), len(agent.os)) == (40, 100)
    r = client.post("/api/agent/ping", json={"version": "1." + "9" * 60}, headers=_auth(token))
    assert r.status_code == 200 and not r.json().get("hello")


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
    running = client.get("/api/jobs").json()["jobs"][0]
    assert running["started"] and running["finished"] is None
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
    reclaimed = client.get("/api/jobs").json()["jobs"][0]
    assert reclaimed["started"] == running["started"] and reclaimed["finished"] is None


def test_an_expired_lease_unconfirms_and_a_late_finish_is_accepted(world):
    client, settings, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    with new_session() as session:
        expired = dispatch.expire(session, settings,
                                  utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1))
    assert expired == [spec["job"]]
    assert _jobs(client)[0][2] == "queued"   # for an automatic retry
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
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": 5, "running": []})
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


def test_omlx_folder_ties_usage_and_removal_guard_to_the_artifact(world):
    from test_engines import client as engine_client
    from test_engines import engine

    from modelharbor.agent import engines

    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    routes = {
        "/admin/api/models": {"models": [
            {"id": "m", "model_path": str(roots["ssd"] / "hf/org/m"), "loaded": True}]},
        "/admin/api/activity": {"active_models": {"models": [
            {"id": "m", "active_requests": 1}]}},
    }
    for total in (4, 7):
        routes["/admin/api/stats?scope=session&model=m"] = {"total_requests": total}
        report = engines.read(engine("omlx", name="mlx-live-shape"), roots, engine_client(routes))
        assert client.post("/api/agent/engines", headers=_auth(token),
                           json={"engines": [report]}).status_code == 204
    model = client.get("/api/catalog/artifacts").json()[0]
    assert model["id"] == art and model["loaded_on"] == ["mlx-live-shape"]
    assert model["requests_30d"] == 3
    assert client.get(f"/api/catalog/artifacts/{art}/removal").json()["refusals"]


def test_omlx_gguf_guard_scopes_only_unambiguous_loads(world, tmp_path, monkeypatch):
    from test_engines import client as engine_client
    from test_engines import engine, gguf_wrapper

    from modelharbor.agent import engines

    client, _, roots = world
    _, token = _add_agent(client)
    loaded = _artifact(roots, on="ssd")
    other = _artifact(roots, on="ssd", alias="other")
    with new_session() as session:
        art = session.get(Artifact, loaded)
        art.format = "gguf"
        art.files.append(ArtifactFile(path="chat.gguf", size=1))
        session.commit()
    wrapper, link = gguf_wrapper(tmp_path, roots["ssd"] / "hf/org/m", monkeypatch)
    link("chat.gguf")
    link("mmproj-model.gguf")

    def report():
        routes = {"/admin/api/models": {"models": [
            {"id": "chat", "model_path": str(wrapper), "loaded": True}]}}
        r = engines.read(engine("omlx"), roots, engine_client(routes))
        assert client.post("/api/agent/engines", headers=_auth(token),
                           json={"engines": [r]}).status_code == 204

    def refusals(artifact):
        return client.get(f"/api/catalog/artifacts/{artifact}/removal").json()["refusals"]

    report()
    assert any("omlx" in why for why in refusals(loaded))
    assert not refusals(other)
    link("second.gguf")
    report()
    for artifact in (loaded, other):
        assert any("unknown loaded model" in why for why in refusals(artifact))


def test_ambiguous_engine_folder_guards_both_variants_until_identified(world):
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    first = _artifact(roots, on="ssd", alias="shared")
    second = _artifact(roots, on="ssd", alias="other")
    with new_session() as session:
        variant = session.get(Artifact, second)
        variant.repo = "org/shared"
        variant.copies[0].path = "hf/org/shared"
        variant.files.append(ArtifactFile(path="other.gguf", size=1))
        session.commit()

    model = {"model": "shared", "tier": "ssd", "dir": "hf/org/shared", "loaded": True}
    report = {"name": "mlx", "type": "omlx", "models": [model]}
    fresh = client.post(f"/api/agent/jobs/{spec['job']}/progress", headers=_auth(token),
                        json={"claim": spec["claim"], "guard_reports": [report]})
    assert "unknown loaded model" in fresh.json()["guard"]
    model["alias"] = "m"  # an unrelated alias cannot disambiguate the shared folder
    assert client.post("/api/agent/engines", headers=_auth(token),
                       json={"engines": [report]}).status_code == 204
    for art in (first, second):
        preview = client.get(f"/api/catalog/artifacts/{art}/removal").json()
        assert any("unknown loaded model" in r for r in preview["refusals"])

    model["file"] = "other.gguf"
    assert client.post("/api/agent/engines", headers=_auth(token),
                       json={"engines": [report]}).status_code == 204
    loaded = [a["id"] for a in client.get("/api/catalog/artifacts").json() if a["loaded_on"]]
    assert loaded == [second]


def test_fresh_guard_checks_other_agents_reports_received_after_claim(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _, other = _add_agent(client, name="watcher", tiers=())
    spec = _claimed(client, token, roots)
    engine = {"name": "swap", "type": "llama-swap", "models": [
        {"model": "chat", "alias": "m", "loaded": True}]}
    assert client.post("/api/agent/engines", headers=_auth(other),
                       json={"engines": [engine]}).status_code == 204
    fresh = client.post(f"/api/agent/jobs/{spec['job']}/progress", headers=_auth(token),
                        json={"claim": spec["claim"], "guard_reports": []})
    assert fresh.json()["guard"] == "swap has m loaded"


def test_unidentified_load_blocks_serving_removal_until_unloaded(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    art = _artifact(roots, on="ssd")

    def report(loaded):
        engine = {"name": "mlx", "type": "omlx", "models": [
            {"model": "mystery", "tier": "ssd", "dir": "hf/org/missing", "loaded": loaded}]}
        assert client.post("/api/agent/engines", headers=_auth(token),
                           json={"engines": [engine]}).status_code == 204

    report(True)
    preview = client.get(f"/api/catalog/artifacts/{art}/removal").json()
    assert any("mlx" in why and "unknown loaded model" in why for why in preview["refusals"])
    _assign(client, art, "flash")
    assert agent.once()  # copying out is safe
    _assign(client, art, "flash")
    waiting = client.get("/api/jobs").json()["waiting"]
    assert any(w["op"] == "remove" and "mlx" in w["reason"] for w in waiting)
    assert not agent.once()
    assert _copies(client) == {"ssd": "verified", "flash": "verified"}

    report(False)
    _assign(client, art, "flash")
    assert agent.once()
    assert _copies(client) == {"flash": "verified"}


def test_unknown_load_blocks_replacement_but_not_new_copy(world):
    from modelharbor.tiers import jobs

    client, _, roots = world
    _, token = _add_agent(client)
    old = _artifact(roots, on="ssd")
    new = _artifact(roots, on="flash", alias="new")
    other = _artifact(roots, on="flash", alias="other")
    with new_session() as session:
        previous, current = session.get(Artifact, old), session.get(Artifact, new)
        previous.superseded_by_id = new
        session.flush()
        current.alias, current.repo, current.revision = "m", "org/m", "b" * 40
        session.commit()
    report = {"name": "mlx", "type": "omlx", "models": [{"model": "?", "loaded": True}]}
    assert client.post("/api/agent/engines", headers=_auth(token),
                       json={"engines": [report]}).status_code == 204
    with new_session() as session:
        tier = session.get(Artifact, old).copies[0].tier
        for op in ("copy", "download", "import"):
            job = TransferJob(artifact_id=new, tier_id=tier.id, op=op, state="queued",
                              rule="assign", reason="test")
            session.add(job)
            session.flush()
            reason = jobs.blocked(session, job)
            assert reason and "mlx" in reason and "unknown loaded model" in reason
            session.rollback()
        job = TransferJob(artifact_id=other, tier_id=tier.id, op="copy", state="queued",
                          rule="assign", reason="test")
        session.add(job)
        session.flush()
        assert jobs.blocked(session, job) is None


# ------------------------------------------------------------------ the front door's report

def _rev(alias: str, commit: str = "a") -> str:
    return f"{alias}@{commit * 40}"


def _berth(*, loaded=(), workloads=(), **kw) -> dict:
    """A report on Berth: `loaded` as (alias, revision), `workloads` as (name, alias, draft)."""
    return {"name": "berth", "type": "berth", "url": "http://127.0.0.1:8769",
            "models": [{"model": a, "alias": a, "revision": r, "loaded": True}
                       for a, r in loaded],
            "workloads": [{"name": n, "alias": a, "draft": d} for n, a, d in workloads], **kw}


SILENT = {"name": "berth", "type": "berth", "reachable": False, "error": "refused",
          "models": []}


def _report(client, token, *engines) -> None:
    r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": list(engines)})
    assert r.status_code == 204, r.text


def _updated(roots) -> tuple[int, int]:
    """Alias `m` moved to a newer revision on flash; the older one is still on ssd."""
    old = _artifact(roots, on="ssd")
    new = _artifact(roots, on="flash", alias="new")
    with new_session() as session:
        previous, current = session.get(Artifact, old), session.get(Artifact, new)
        previous.superseded_by_id = new
        session.flush()
        current.alias, current.repo, current.revision = "m", "org/m", "b" * 40
        session.commit()
    return old, new


def _in_use() -> set[int]:
    from modelharbor.tiers.state import in_use_ids
    with new_session() as session:
        return in_use_ids(session)


def _fresh(agent_id: int, artifact: int, *reports: dict, op: str = "remove") -> str | None:
    """What the check just before a serving-tier job changes files says."""
    from modelharbor.catalog.models import Tier
    from modelharbor.tiers.engines import fresh_guard
    with new_session() as session:
        job = TransferJob(artifact=session.get(Artifact, artifact), op=op, agent_id=agent_id,
                          tier=session.scalars(select(Tier).where(Tier.name == "ssd")).one())
        reason = fresh_guard(session, job, list(reports))
        session.rollback()
        return reason


def test_a_front_doors_workload_keeps_its_model_and_named_draft(world):
    from modelharbor.catalog.models import Dependency, DependencyKind

    client, _, roots = world
    agent_id, token = _add_agent(client)
    model, draft, other, projector = (
        _artifact(roots, on="ssd", alias=a) for a in ("m", "draft", "other-draft", "mmproj"))
    with new_session() as session:
        for needs, kind in ((draft, "draft"), (other, "draft"), (projector, "projector")):
            session.add(Dependency(artifact_id=model, requires_id=needs,
                                   kind=DependencyKind(kind)))
        session.commit()

    plain = _berth(workloads=[("chat", "m", None)])
    drafting = _berth(workloads=[("coding", "m", "draft")])
    _report(client, token, plain)
    assert _in_use() == {model, projector}
    assert _fresh(agent_id, draft, plain) is None
    assert "in use" in _fresh(agent_id, draft, drafting)      # changed since the last report
    assert _fresh(agent_id, model, plain) == "workload chat points to m"
    assert "dependency of m" in _fresh(agent_id, projector, plain)

    _report(client, token, drafting)
    assert _in_use() == {model, projector, draft}
    refused = client.get(f"/api/catalog/artifacts/{model}/removal").json()["refusals"]
    assert "workload coding points to m: point it at another model first" in refused

    _report(client, token, SILENT)
    assert _in_use() == {model, projector, draft}             # the last report still guards
    _report(client, token, {k: v for k, v in _berth().items() if k != "workloads"})
    assert _in_use() == {model, projector, draft}             # and no list is not an empty one
    _report(client, token, _berth())
    assert _in_use() == set()


def test_a_load_guards_its_exact_revision_and_a_workload_the_current_one(world):
    client, _, roots = world
    agent_id, token = _add_agent(client)
    old, new = _updated(roots)

    workload = _berth(workloads=[("chat", "m", None)])
    _report(client, token, workload)
    assert _in_use() == {new}                                 # the update is not held back
    assert _fresh(agent_id, new, workload, op="copy") is None
    assert _fresh(agent_id, old, workload) is None

    loaded_old = _berth(loaded=[("m", _rev("m", "a"))])
    _report(client, token, loaded_old)
    assert _in_use() == {old}
    assert "loaded" in _fresh(agent_id, new, loaded_old, op="copy")   # it replaces old
    assert "loaded" in _fresh(agent_id, old, loaded_old)

    loaded_new = _berth(loaded=[("m", _rev("m", "b"))])
    _report(client, token, loaded_new)
    assert _in_use() == {new}
    assert _fresh(agent_id, old, loaded_new) is None

    unknown = _berth(loaded=[("m", "m@never-seen")])          # protects every revision
    _report(client, token, unknown)
    assert _in_use() == {old, new}
    assert "loaded" in _fresh(agent_id, old, unknown)


def test_a_load_no_name_points_to_guards_its_revision_and_dependencies(world, monkeypatch):
    """An edit pointed the workload at another model; the load is only finishing its requests."""
    from modelharbor.agent.engines import adapters

    client, _, roots = world
    agent_id, token = _add_agent(client)
    old, new = _updated(roots)
    draft, other = (_artifact(roots, on="ssd", alias=a) for a in ("draft", "other"))
    monkeypatch.setenv("BERTH_TEST_TOKEN", "test-hook")
    load = {"id": "7f3c", "names": [], "alias": "m", "revision": _rev("m"),
            "engine": "llama-server", "in_flight": 0, "queued": 0, "last_request_at": None,
            "dependencies": [{"alias": "draft", "revision": _rev("draft"), "role": "draft"}]}
    state = {"workloads": [{"name": "coding", "alias": "other", "draft": None}],
             "loaded": [load], "loading": []}
    monkeypatch.setattr(adapters, "_get", lambda *_: state)
    agent = _host(client, token, roots)
    agent.cfg.engines = [{"name": "berth", "type": "berth", "url": "http://127.0.0.1:8769",
                          "key_env": "BERTH_TEST_TOKEN"}]
    agent.poll_engines()
    assert _in_use() == {old, draft, other}                   # not `new`, m's current revision
    report = agent.engine_reports()
    assert _fresh(agent_id, old, *report) == "berth has m@aaaaaaaa loaded"
    assert _fresh(agent_id, draft, *report) == "berth has draft loaded"
    state["loaded"] = []
    agent.poll_engines()
    assert _in_use() == {other}


def test_a_silent_front_door_stops_changes_on_the_serving_tier(world):
    client, _, roots = world
    agent_id, token = _add_agent(client)
    other_id, other = _add_agent(client, name="watcher", tiers=())
    art = _artifact(roots, on="ssd")
    assert _fresh(agent_id, art) is None                      # no front door here
    assert "did not answer" in _fresh(agent_id, art, SILENT)  # not even reported yet
    _report(client, token, _berth())
    assert _fresh(agent_id, art, _berth()) is None
    assert "did not answer" in _fresh(agent_id, art, SILENT)
    assert "did not answer" in _fresh(agent_id, art)
    # Only the agent beside the front door can read it, whatever another one sends.
    assert "did not answer" in _fresh(other_id, art, _berth())


def test_a_removal_waits_until_the_front_door_answers_or_is_taken_out(world, monkeypatch):
    from modelharbor.agent.engines import adapters

    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    monkeypatch.setenv("BERTH_TEST_TOKEN", "test-hook")
    answers = {"state": None}

    def state(*_):
        if answers["state"] is None:
            raise OSError("refused")
        return answers["state"]

    monkeypatch.setattr(adapters, "_get", state)
    agent = _host(client, token, roots)
    agent.cfg.engines = [{"name": "berth", "type": "berth", "url": "http://127.0.0.1:8769",
                          "key_env": "BERTH_TEST_TOKEN"}]
    agent.hello()                                             # listed, never read yet
    art = _artifact(roots, on="ssd")
    refusals = client.get(f"/api/catalog/artifacts/{art}/removal").json()["refusals"]
    assert any("berth cannot be read (not reported)" in r for r in refusals)
    _assign(client, art, "flash")
    assert agent.once()                                       # copying out changes nothing
    _assign(client, art, "flash")
    assert not agent.once()

    def attempt() -> str | None:
        """The agent claims the removal and runs it as far as the check lets it."""
        with new_session() as session:   # past the wait a released job gets
            session.scalars(select(TransferJob).where(
                TransferJob.op == "remove")).one().not_before = None
            session.commit()
        assert agent.once()
        return next(j for j in client.get("/api/jobs").json()["jobs"]
                    if j["op"] == "remove")["detail"]

    # It answered the last poll and is silent at the check just before deleting.
    empty = {"workloads": [], "loaded": [], "loading": []}
    answers["state"] = empty
    agent.poll_engines()
    answers["state"] = None
    assert "berth did not answer" in attempt()
    # A workload saved since the last poll is seen by that check too.
    answers["state"] = empty | {"workloads": [{"name": "chat", "alias": "m", "draft": None}]}
    assert "workload chat points to m" in attempt()
    assert _copies(client) == {"ssd": "verified", "flash": "verified"}
    assert (roots["ssd"] / "hf/org/m/sub/config.json").exists()

    answers["state"] = None
    agent.poll_engines()
    agent.cfg.engines = []                                    # the user says it is gone
    agent.hello()
    assert attempt() is None
    assert _copies(client) == {"flash": "verified"}


def test_remove_model_needs_a_front_door_report_that_is_not_stale(world):
    from modelharbor.catalog.models import EngineStatus

    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots)                                    # no copy on the serving tier

    def preview():
        return client.get(f"/api/catalog/artifacts/{art}/removal").json()["refusals"]

    _report(client, token, _berth())
    assert preview() == []
    _report(client, token, SILENT)
    assert len(preview()) == 1 and "not reachable" in preview()[0]
    assert client.post(f"/api/catalog/artifacts/{art}/remove",
                       json={"confirm": "m"}).status_code == 409
    _report(client, token, _berth())
    with new_session() as session:
        session.scalars(select(EngineStatus)).one().seen -= dt.timedelta(minutes=5)
        session.commit()
    assert len(preview()) == 1 and "stale" in preview()[0]


# An engine behind the front door is read twice: by its own adapter and in Berth's state.

def _omlx(*models: dict, **kw) -> dict:
    """A direct report on the oMLX that Berth fronts."""
    return {"name": "omlx", "type": "omlx", "url": "http://127.0.0.1:8001", "loads": "itself",
            "front_door": "berth", "models": list(models), **kw}


def _direct(alias: str, **kw) -> dict:
    return {"model": f"{alias}-mlx", "tier": "ssd", "dir": f"hf/org/{alias}", "loaded": True,
            **kw}


def _drafted(roots) -> tuple[int, int]:
    from modelharbor.catalog.models import Dependency, DependencyKind
    model, draft = (_artifact(roots, on="ssd", alias=a) for a in ("m", "draft"))
    with new_session() as session:
        session.add(Dependency(artifact_id=model, requires_id=draft, kind=DependencyKind.draft))
        session.commit()
    return model, draft


@pytest.mark.parametrize("door_first", [True, False])
def test_a_model_an_engine_and_its_front_door_both_report_is_one_load(world, door_first):
    client, _, roots = world
    agent_id, token = _add_agent(client)
    model, draft = _drafted(roots)
    both = [_berth(loaded=[("m", _rev("m"))]), _omlx(_direct("m"))]
    _report(client, token, *(both if door_first else both[::-1]))
    assert _in_use() == {model}                       # the front door names no draft
    assert _fresh(agent_id, draft, *both) is None
    assert _fresh(agent_id, model, *both) == "berth has m loaded"
    in_use = {a["label"]: a["in_use"] for a in client.get("/api/catalog/artifacts").json()}
    assert [r["name"] for r in in_use["m"]] == ["berth"]

    drafting = [_berth(loaded=[("m", _rev("m")), ("draft", _rev("draft"))]), both[1]]
    assert _fresh(agent_id, draft, *drafting) == "berth has draft loaded"
    _report(client, token, _berth(), _omlx())         # unloaded: nothing lingers
    assert _in_use() == set()


def test_what_only_the_engine_reports_keeps_the_full_guard(world):
    """Loaded past the front door, or the front door is not the engine's: the engine does not
    name its draft, so every linked one stays in use."""
    client, _, roots = world
    agent_id, token = _add_agent(client)
    model, draft = _drafted(roots)
    held = _berth(loaded=[("m", _rev("m"))])
    for reports in (
            [_berth(), _omlx(_direct("m"))],                         # not in Berth's state
            [held, _omlx(_direct("m"), front_door=None)],            # not said to be behind it
            [held, _omlx(_direct("m"), front_door="other")],         # behind one not reported
            [_berth(loaded=[("draft", _rev("draft"))]), _omlx(_direct("m"))]):
        _report(client, token, *reports)
        assert _in_use() == {model, draft}, reports
        assert _fresh(agent_id, model, *reports) == "omlx has m loaded", reports


def test_only_the_same_agents_front_door_covers_an_engine(world):
    client, _, roots = world
    _, one = _add_agent(client)
    _, two = _add_agent(client, "ai-02")
    model, draft = _drafted(roots)
    _report(client, one, _berth(loaded=[("m", _rev("m"))]))
    _report(client, two, _omlx(_direct("m")))
    assert _in_use() == {model, draft}


def test_an_engine_behind_a_silent_front_door_still_guards(world):
    client, _, roots = world
    agent_id, token = _add_agent(client)
    model, draft = _drafted(roots)
    _report(client, token, _berth(), _omlx())
    _report(client, token, SILENT, _omlx(_direct("m")))
    assert _in_use() == {model, draft}
    assert "did not answer" in _fresh(agent_id, draft, SILENT, _omlx(_direct("m")))


@pytest.mark.parametrize("door_first", [True, False])
def test_use_both_report_is_counted_once(world, door_first):
    """The engine's own counters win; without any, the front door's estimate counts."""
    from modelharbor.catalog.models import UsageHour

    client, _, roots = world
    _, token = _add_agent(client)
    model = _artifact(roots, on="ssd")

    def report(door_busy, **counts):
        door = _berth(loaded=[("m", _rev("m"))])
        door["models"][0] |= {"requests": None, "busy": door_busy}
        pair = [door, _omlx(_direct("m", **counts))]
        _report(client, token, *(pair if door_first else pair[::-1]))
        with new_session() as session:
            rows = session.scalars(select(UsageHour).where(UsageHour.artifact_id == model)).all()
            return (sum(r.requests for r in rows), sum(r.tokens_out for r in rows),
                    sum(r.seconds_loaded for r in rows) / 15)

    assert report(True, requests=3, tokens_out=70) == (3, 70, 1)
    assert report(True, requests=0) == (3, 70, 2)             # the engine counts it next time
    assert report(True, requests=None, tokens_out=5) == (4, 75, 3)
    assert report(True, requests=None) == (5, 75, 4)
    assert report(False, requests=None, busy=True) == (6, 75, 5)
    assert report(False, requests=None) == (6, 75, 6)


@pytest.mark.parametrize("door_first", [True, False])
def test_use_after_unload_that_both_report_is_counted_once(world, door_first):
    """Berth's counts and the engine's own also cover a model that is out of memory again."""
    client, _, roots = world
    _, token = _add_agent(client)
    model = _artifact(roots, on="ssd")

    def report(engine_requests):
        door = _berth(loaded=[("m", _rev("m"))])
        door["models"][0] |= {"loaded": False, "requests": 2}
        pair = [door, _omlx(_direct("m", loaded=False, requests=engine_requests))]
        _report(client, token, *(pair if door_first else pair[::-1]))
        return sum(row[0] for row in _usage_rows(model))

    assert report(2) == 2                    # the engine's own count
    assert report(0) == 4                    # it counted none: the front door's
    assert _in_use() == set()


def _usage_rows(art):
    from modelharbor.catalog.models import UsageHour
    with new_session() as session:
        return [(r.requests, r.tokens_in, r.tokens_out, r.estimated) for r in
                session.scalars(select(UsageHour).where(UsageHour.artifact_id == art))]


def _report_no_counter(client, token, busy=False, tokens_in=0, tokens_out=0):
    report = {"engines": [{"name": "llama", "type": "llama-server", "models": [
        {"model": "m", "tier": "ssd", "dir": "hf/org/m", "loaded": True, "busy": busy,
         "requests": None, "tokens_in": tokens_in, "tokens_out": tokens_out}]}],
        "interval_s": 15}
    r = client.post("/api/agent/engines", json=report, headers=_auth(token))
    assert r.status_code == 204, r.text
    return next(x for x in client.get("/api/catalog/artifacts").json() if x["label"] == "m")


def test_token_growth_without_a_request_counter_counts_as_use(world):
    """Issue 105: an engine with token counters but no request counter."""
    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    a = _report_no_counter(client, token)  # no growth, not busy: no use
    assert a["last_used"] is None and a["requests_30d"] == 0
    a = _report_no_counter(client, token, tokens_in=45, tokens_out=15)
    assert a["last_used"] and a["requests_30d"] == 1
    assert _usage_rows(art) == [(1, 45, 15, True)]
    assert client.get(f"/api/catalog/artifacts/{art}/usage").json()["estimated"] is True
    # Busy and grown in one report: still one use, not two.
    a = _report_no_counter(client, token, busy=True, tokens_in=5, tokens_out=0)
    assert a["requests_30d"] == 2 and _usage_rows(art) == [(2, 50, 15, True)]


def test_a_busy_poll_without_counters_still_counts_one_use(world):
    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    a = _report_no_counter(client, token, busy=True)
    assert a["last_used"] and a["requests_30d"] == 1
    assert _usage_rows(art) == [(1, 0, 0, True)]


def test_a_null_token_count_from_an_agent_reads_as_zero(world):
    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    a = _report_no_counter(client, token, tokens_in=None, tokens_out=None)
    assert a["last_used"] is None and _usage_rows(art) == [(0, 0, 0, False)]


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
    assert _tiers(client)["ssd"]["access_error"] is None  # expected, not an error
    assert _tiers(client)["ssd"]["read_only_note"].startswith(
        "workstation has ssd read-only (agent.yml): no agent writes ssd")
    assert workstation.once() is False


def test_the_full_check_waits_on_the_tiers_of_a_running_job(world, monkeypatch):
    """The read and write check that is due waits for the job (issue 31); the look that
    writes no file does not (issue 303, test_tier_reach.py)."""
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


def _split_hosts(client, roots, fetched=None):
    """ai-01 works ssd only, workstation flash only: nobody reads ssd and writes flash."""
    _, ai = _add_agent(client, tiers=("ssd",))
    _, ws = _add_agent(client, name="workstation", tiers=("flash",))
    _markers(client, ai, roots)
    inference = _host(client, ai, {"ssd": roots["ssd"]})
    inference.hello()

    def fetch(repo, revision, path, directory, progress):
        fetched.append((repo, revision, path))
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_bytes(FILES[path])
        progress(len(FILES[path]))

    workstation = _host(client, ws, {"flash": roots["flash"]}, name="workstation")
    workstation.fetch = fetch
    workstation.hello()
    return inference, workstation


NO_COPIER = ("no agent reads ssd and writes flash: "
             "workstation does not have ssd in its agent.yml; "
             "ai-01 does not have flash in its agent.yml; "
             "map the serving tier ssd on workstation's agent (`read_only: true` is enough)")


def test_when_nobody_can_copy_out_of_serving_a_download_is_proposed_in_its_place(world):
    """Issue 33: assigned colder with its only copy on the serving tier and no agent that
    reads it and writes the ready tier, the artifact's locked commit is proposed for download
    to the ready tier; the assignment does not approve it. Approved, the ready tier's agent
    downloads it, and the serving copy is removed after it verifies."""
    client, _, roots = world
    fetched: list[tuple[str, str, str]] = []
    inference, workstation = _split_hosts(client, roots, fetched)
    art = _artifact(roots, on="ssd")
    _assign(client, art, "flash")  # assigned colder
    job = client.get("/api/jobs").json()["jobs"][0]
    assert (job["op"], job["tier"], job["state"], job["rule"]) == (
        "download", "flash", "proposed", "redownload")
    assert job["source_tier"] is None
    assert job["reason"] == ("download from the source in place of a copy (assigned to "
                             f"flash): {NO_COPIER}")
    assert workstation.once() is False and inference.once() is False  # waits for the user
    assert _copies(client) == {"ssd": "verified"}

    assert client.post(f"/api/jobs/{job['id']}/approve").status_code == 200
    assert inference.once() is False
    assert workstation.once() is True
    assert sorted(fetched) == sorted(("org/m", "a" * 40, p) for p in FILES)
    assert _copies(client)["flash"] == "verified"
    # The assignment's own removal of the hotter copy proceeds, as after a copy.
    from modelharbor.tiers import jobs as jobq

    with new_session() as session:  # the worker's next pass
        jobq.reconcile(session)
    assert _jobs(client)[-1] == ("remove", "ssd", "queued", None)
    assert inference.once() is True
    assert _copies(client) == {"flash": "verified"}
    assert not (roots["ssd"] / "hf/org/m").exists()


def test_a_local_artifact_nobody_can_copy_waits_and_says_why(world):
    client, _, roots = world
    inference, workstation = _split_hosts(client, roots, [])
    art = _artifact(roots, on="ssd")
    with new_session() as session:
        session.get(Artifact, art).source = "local"
        session.commit()
    _assign(client, art, "flash")
    out = client.get("/api/jobs").json()
    assert out["jobs"] == []
    assert out["waiting"] == [{"op": "copy", "artifact": "m", "tier": "flash", "reason": (
        f"waiting: {NO_COPIER}; a local artifact has no source to download it from again")}]
    assert workstation.once() is False and inference.once() is False


def test_a_configured_copier_that_is_offline_leaves_the_copy_waiting(world):
    """The routing counts agents as configured, not as connected: a copier that is away
    leaves a copy job that waits, and nothing is proposed for download."""
    client, s, roots = world
    _, ai = _add_agent(client, tiers=("ssd",))
    _, ws = _add_agent(client, name="workstation", tiers=("flash",))
    _markers(client, ai, roots)
    _host(client, ai, {"ssd": roots["ssd"]}).hello()
    _host(client, ws, roots, name="workstation", read_only=("ssd",)).hello()
    with new_session() as session:  # workstation stops pinging
        for a in session.scalars(select(Agent)):
            a.last_ping, a.active = utcnow() - dt.timedelta(hours=1), False
        session.commit()
    _assign(client, _artifact(roots, on="ssd"), "flash")
    assert _jobs(client) == [("copy", "flash", "queued", None)]
    assert _wait(client) == ("waiting: no agent reads ssd and writes flash: "
                             "workstation is not connected; ai-01 is not connected")


def test_an_agent_without_checks_is_not_blocked(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    info = ServiceClient("http://testserver", token, http=client).tiers(list(roots))["tiers"]
    tiers = {n: {"path": str(p), "present": True, "marker": info[n]["marker_id"]}
             for n, p in roots.items()}
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": 5, "tiers": tiers})
    assert r.status_code == 200
    t = _reported(client)
    assert t["ssd"]["reached"] and t["ssd"]["read"] is None and t["ssd"]["checked"] is None
    _assign(client, _artifact(roots), "ssd")
    assert _wait(client) is None


def test_the_local_agent_checks_its_tiers(world, tmp_path, monkeypatch):
    from modelharbor.agent.local import LocalAgent
    from modelharbor.catalog.models import Tier

    client, settings, _ = world
    local = {"ssd": tmp_path / "svc" / "ssd" / "models",
             "flash": tmp_path / "svc" / "flash" / "models"}
    for name, root in local.items():
        root.mkdir(parents=True)
        settings.local_roots[name] = str(root.parent)
        r = client.patch(f"/api/tiers/{_tier_id(client, name)}", json={"local_agent": True})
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

    # A new folder is checked afresh.
    r = client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}", json={"folder": "other"})
    assert r.status_code == 200, r.text
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        assert tier.local_access is None


# ------------------------------------------------------------------ scans and imports (issue 24)
GGUF = {"m-Q4.gguf": b"q" * 3000, "config.json": b'{"a": 1}'}


def _put(root: Path, folder: str, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        target = root / folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _entry(alias="m", repo="org/m", files=None) -> int:
    """A registry entry with a lock (sizes and sha256) and no copy anywhere."""
    files = files or GGUF
    with new_session() as session:
        art = Artifact(alias=alias, repo=repo, format="gguf", quantization="Q4",
                       revision="a" * 40, total_bytes=sum(len(b) for b in files.values()))
        for path, data in files.items():
            art.files.append(ArtifactFile(path=path, size=len(data),
                                          sha256=hashlib.sha256(data).hexdigest()))
        session.add(art)
        session.commit()
        return art.id


def _scan(client, tier="flash") -> dict:
    r = client.post("/api/scans", json={"tier_id": _tier_id(client, tier)})
    assert r.status_code == 201, r.text
    return r.json()[0]


def _scan_now(client, scan_id) -> dict:
    return next(s for s in client.get("/api/scans").json() if s["id"] == scan_id)


def _found(client) -> list[dict]:
    return client.get("/api/found").json()


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.startswith(".modelharbor")}


def _ready(client, roots, **kw) -> HostAgent:
    """A host agent that works both tiers, has their markers and said hello."""
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots, **kw)
    agent.hello()
    return agent


def _disconnect(name="ai-01") -> None:
    with new_session() as session:
        agent = session.scalars(select(Agent).where(Agent.name == name)).one()
        agent.last_ping = utcnow() - dt.timedelta(hours=1)
        agent.active = False
        session.commit()


def test_a_host_agent_scans_a_tier_and_imports_what_it_found(world):
    """Acceptance: with the local agent off and a host agent connected, a scan produces
    found models, and an import ends with a verified copy in the library folder."""
    client, _, roots = world
    agent = _ready(client, roots)
    _put(roots["flash"], "org/m", GGUF)
    art = _entry()
    assert not any(t["local_agent"] for t in client.get("/api/tiers").json())

    scan = _scan(client)
    assert _scan_now(client, scan["id"])["state"] == "queued"  # an agent takes it up
    before = _files(roots["flash"])
    assert agent.once() is True
    done = _scan_now(client, scan["id"])
    assert (done["state"], done["found"]) == ("done", 1)
    assert _files(roots["flash"]) == before  # a scan changes no file
    [f] = _found(client)
    assert (f["tier"], f["path"], f["layout"], f["key"]) == ("flash", "org/m", "owner-repo", "Q4")
    assert f["match"]["alias"] == "m"

    r = client.post(f"/api/found/{f['id']}/import", json={})
    assert r.status_code == 201, r.text
    job = r.json()["job"]
    assert (job["op"], job["has_agent"], job["waits_for"]) == ("import", True, None)
    assert agent.once() is True
    assert _jobs(client)[-1] == ("import", "flash", "done", "ai-01")
    assert _copies(client) == {"flash": "verified"}
    assert _files(roots["flash"]) == {f"hf/org/m/{k}": v for k, v in GGUF.items()}
    assert _found(client)[0]["state"] == "imported"
    with new_session() as session:
        assert session.get(Artifact, art).copies[0].path == "hf/org/m"
    # A scan now finds nothing new: the copy record covers the files.
    again = _scan(client)
    assert agent.once() is True and _scan_now(client, again["id"])["found"] == 0


def test_an_agent_that_scanned_ran_jobs_and_reported_engines_can_be_removed(world):
    """Every row that names the agent (finished scans and jobs, engine states and the
    profiles its reports made) is cleared or deleted with it; a scan it is running refuses
    the removal, as a running job does."""
    client, _, roots = world
    agent = _ready(client, roots)
    _put(roots["flash"], "org/m", GGUF)
    _entry()
    scan = _scan(client)
    assert agent.once() is True and _scan_now(client, scan["id"])["state"] == "done"
    [f] = _found(client)
    assert client.post(f"/api/found/{f['id']}/import", json={}).status_code == 201
    assert agent.once() is True and _jobs(client)[-1][2] == "done"
    with new_session() as session:   # what its engine reports left
        agent_id = session.scalars(select(Agent.id)).one()
        art_id = session.scalars(select(Artifact.id)).one()
        session.add_all([
            EngineState(agent_id=agent_id, engine="llama", model="m", artifact_id=art_id),
            EngineProfile(host="ai-01", agent_id=agent_id, engine="llama", name="p",
                          artifact_id=art_id, active=True)])
        session.commit()
    for t in ("ssd", "flash"):
        client.patch(f"/api/tiers/{_tier_id(client, t)}", json={"clear_agent": True})

    with new_session() as session:   # a scan it holds right now
        running = Scan(tier_id=_tier_id(client, "flash"), state="running", agent_id=agent_id,
                       claim_id="c1")
        session.add(running)
        session.commit()
        running_id = running.id
    r = client.delete(f"/api/agents/{agent_id}")
    assert r.status_code == 409 and "scan" in r.json()["detail"]
    with new_session() as session:
        session.get(Scan, running_id).state = "done"
        session.commit()

    assert client.delete(f"/api/agents/{agent_id}").status_code == 204
    with new_session() as session:
        assert session.get(Agent, agent_id) is None
        assert {s.agent_id for s in session.scalars(select(Scan))} == {None}
        assert {j.agent_id for j in session.scalars(select(TransferJob))} == {None}
        assert session.scalars(select(EngineState)).all() == []
        assert session.scalars(select(EngineProfile)).all() == []


def test_with_no_agent_connected_scans_and_imports_wait_and_say_why(world):
    """Acceptance: no agent connected for the tier, the scan stays queued with the reason."""
    client, settings, roots = world
    scan = _scan(client)  # no agent, no local agent
    s = _scan_now(client, scan["id"])
    assert s["state"] == "waiting" and s["detail"] == (
        "waiting: no agent works on flash: choose an agent for flash on the Tiers page, or "
        "tick Local agent for flash if this service reaches it")

    agent = _ready(client, roots)
    assert _scan_now(client, scan["id"])["state"] == "queued"
    _disconnect()
    s = _scan_now(client, scan["id"])
    assert s["state"] == "waiting"
    assert s["detail"] == "waiting for agent ai-01, which is not connected"
    with new_session() as session:  # the worker's pass records it too
        from modelharbor.catalog import found as store
        store.park_scans(session, settings)
    assert client.get("/api/scans").json()[0]["detail"] == s["detail"]

    # Connected again, it runs; an import then waits the same way while it is gone.
    agent.hello()
    _put(roots["flash"], "org/m", GGUF)
    _entry()
    assert agent.once() is True and _scan_now(client, scan["id"])["state"] == "done"
    _disconnect()
    job = client.post(f"/api/found/{_found(client)[0]['id']}/import", json={}).json()["job"]
    assert job["waits_for"] == "waiting for agent ai-01, which is not connected"
    assert job["has_agent"] is False


def test_a_hash_mismatch_on_a_host_agent_moves_nothing(world):
    """Acceptance: a file that differs from the lock leaves every file where it was."""
    client, _, roots = world
    agent = _ready(client, roots)
    _entry()
    _put(roots["flash"], "org/m", GGUF | {"m-Q4.gguf": b"x" * 3000})  # right size, wrong bytes
    _scan(client)
    agent.once()
    before = _files(roots["flash"])
    found_id = _found(client)[0]["id"]
    assert client.post(f"/api/found/{found_id}/import", json={}).status_code == 201
    assert agent.once() is True
    job = client.get("/api/jobs").json()["jobs"][0]
    assert job["state"] == "failed" and "sha256 mismatch for m-Q4.gguf" in job["detail"]
    assert _files(roots["flash"]) == before
    assert _copies(client) == {} and _found(client)[0]["state"] == "new"


def _kept(found_id: int) -> tuple[dict | None, dict | None]:
    from modelharbor.catalog.models import FoundModel

    with new_session() as session:
        row = session.get(FoundModel, found_id)
        return row.hashes, row.hash_check


def test_a_host_agents_hashes_after_a_mismatch_reach_the_found_model(world):
    """Issue 25: the sha256 the agent read go back with the failed result, and the found
    model waits for the search for the commit they came from."""
    client, _, roots = world
    agent = _ready(client, roots)
    _entry()
    wrong = b"x" * 3000
    _put(roots["flash"], "org/m", GGUF | {"m-Q4.gguf": wrong})
    _scan(client)
    agent.once()
    found_id = _found(client)[0]["id"]
    assert client.post(f"/api/found/{found_id}/import", json={}).status_code == 201
    assert agent.once() is True
    hashes, check = _kept(found_id)
    assert hashes is not None and hashes["m-Q4.gguf"] == hashlib.sha256(wrong).hexdigest()
    assert (check["state"], check["repo"], check["failed"]) == ("searching", "org/m", "a" * 40)
    assert _found(client)[0]["hash_check"]["state"] == "searching"


@pytest.mark.parametrize("report", [
    {"m-Q4.gguf": "not a hash"},
    {"m-Q4.gguf": "a" * 63},
    {"m-Q4.gguf": 7},
    {f"f{i}": "a" * 64 for i in range(5)},    # more entries than the lock has files
    {"elsewhere.gguf": "a" * 64},             # none of the found model's files
    ["m-Q4.gguf"],
])
def test_a_malformed_hash_report_is_dropped_and_the_failure_still_applies(world, report):
    client, _, roots = world
    agent = _ready(client, roots)
    _entry()
    _put(roots["flash"], "org/m", GGUF)
    _scan(client)
    agent.once()
    found_id = _found(client)[0]["id"]
    assert client.post(f"/api/found/{found_id}/import", json={}).status_code == 201
    spec = agent.client.claim([])["spec"]
    assert spec["op"] == "import"
    out = agent.client.finish(spec["job"], spec["claim"], {
        "status": "failed", "reason": "sha256 mismatch for m-Q4.gguf", "found_hashes": report})
    assert out["state"] == "failed"
    assert _kept(found_id) == (None, None)
    assert _found(client)[0]["state"] == "new" and _copies(client) == {}


def test_a_read_only_tier_is_scanned_but_never_imported_into(world):
    client, _, roots = world
    agent = _ready(client, roots, read_only=("flash",))
    # The Library offers Scan from can_scan (the read routing a scan takes), and Import and
    # downloads from has_agent (an agent may write).
    flash = _tiers(client)["flash"]
    assert (flash["can_scan"], flash["has_agent"]) == (True, False)
    _entry()
    _put(roots["flash"], "org/m", GGUF)
    scan = _scan(client)
    assert agent.once() is True and _scan_now(client, scan["id"])["found"] == 1
    before = _files(roots["flash"])
    job = client.post(f"/api/found/{_found(client)[0]['id']}/import", json={}).json()["job"]
    assert job["waits_for"] == "waiting for agent ai-01, which has flash read-only"
    assert agent.once() is False
    assert _jobs(client)[-1][2] == "queued" and _files(roots["flash"]) == before


def test_an_agent_that_does_not_list_scans_is_never_given_one(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    info = ServiceClient("http://testserver", token, http=client).tiers(list(roots))["tiers"]
    tiers = {n: {"path": str(p), "present": True, "marker": info[n]["marker_id"],
                 "read": True, "write": True} for n, p in roots.items()}
    # An agent that lists no ops runs copy, remove and download only.
    r = client.post("/api/agent/hello", headers=_auth(token), json={
        "protocol": 5, "tiers": tiers})
    assert r.status_code == 200
    with new_session() as session:
        assert session.scalars(select(Agent)).one().ops == ["copy", "remove", "download"]
    scan = _scan(client)
    s = _scan_now(client, scan["id"])
    assert s["state"] == "waiting" and s["detail"] == (
        "waiting for agent ai-01, which does not run scans (its hello did not list them)")
    r = client.post("/api/agent/scans/claim", headers=_auth(token))
    assert r.status_code == 204


def _claimed_scan(client, roots) -> tuple[str, dict]:
    _, token = _add_agent(client)
    _markers(client, token, roots)
    _host(client, token, roots).hello()
    _put(roots["flash"], "org/m", GGUF)
    _scan(client)
    r = client.post("/api/agent/scans/claim", headers=_auth(token))
    assert r.status_code == 200, r.text
    return token, r.json()


def test_a_scan_claim_carries_the_tier_marker_and_what_copies_cover(world):
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    assert desc["tier"] == "flash" and desc["marker"] and desc["covered"] == []
    assert desc["page_files"] == 2000
    # Claimed once only.
    assert client.post("/api/agent/scans/claim", headers=_auth(token)).status_code == 204
    # The scan holds the tier: no job there is handed out meanwhile.
    with new_session() as session:
        _, scanning = dispatch.held_folders(session)
        assert _tier_id(client, "flash") in scanning


def test_a_lease_that_expires_during_a_scan_fails_it_and_records_nothing(world):
    client, settings, roots = world
    token, desc = _claimed_scan(client, roots)
    r = client.post("/api/agent/ping", headers=_auth(token), json={
        "state": "running", "scan": desc["scan"], "scan_claim": desc["claim"]})
    assert r.json()["cancel"] is False
    with new_session() as session:
        dispatch.expire(session, settings,
                        utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1))
    s = _scan_now(client, desc["scan"])
    assert s["state"] == "failed" and s["detail"].startswith("the agent stopped reporting")
    page = {"path": "org/m", "key": "Q4", "layout": "owner-repo", "format": "gguf",
            "files": [["m-Q4.gguf", 3000]]}
    r = client.post(f"/api/agent/scans/{desc['scan']}/report", headers=_auth(token),
                    json={"claim": desc["claim"], "page": 0, "found": [page], "final": True})
    assert r.status_code == 409 and _found(client) == []


def test_a_restarted_agent_queues_its_scan_again(world):
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    restarted = _host(client, token, roots)
    assert restarted.hello()["released_scans"] == [desc["scan"]]
    assert _scan_now(client, desc["scan"])["state"] == "queued"
    assert restarted.once() is True and _scan_now(client, desc["scan"])["found"] == 1


def test_a_cancelled_scan_stops_the_agent_and_records_nothing(world, monkeypatch):
    from modelharbor.agent import runner

    client, _, roots = world
    agent = _ready(client, roots)
    _put(roots["flash"], "org/m", GGUF)
    scan = _scan(client)
    real = runner.scan_tier

    def cancel_midway(root, covered, check=None):  # the user cancels while it lists
        assert client.post(f"/api/scans/{scan['id']}/cancel").status_code == 200
        return real(root, covered, check)
    monkeypatch.setattr(runner, "scan_tier", cancel_midway)
    monkeypatch.setattr(runner, "REPORT_EVERY_S", 0.0)
    assert agent.once() is True
    assert _scan_now(client, scan["id"])["state"] == "cancelled" and _found(client) == []


def test_a_cancelled_scan_answers_cancel_to_progress_and_report(world):
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    assert client.post(f"/api/scans/{desc['scan']}/cancel").status_code == 200
    r = client.post(f"/api/agent/scans/{desc['scan']}/progress", headers=_auth(token),
                    json={"claim": desc["claim"]})
    assert r.json() == {"cancel": True}
    r = client.post(f"/api/agent/scans/{desc['scan']}/report", headers=_auth(token),
                    json={"claim": desc["claim"], "page": 0, "found": [], "final": True})
    assert r.json()["cancel"] is True and _scan_now(client, desc["scan"])["state"] == "cancelled"


def test_a_large_scan_report_is_sent_in_pages(world, monkeypatch):
    client, _, roots = world
    monkeypatch.setattr(dispatch, "SCAN_PAGE_FILES", 1)
    agent = _ready(client, roots)
    for name in ("a", "b", "c"):
        _put(roots["flash"], f"org/{name}", {f"{name}-Q4.gguf": b"q" * 10})
    sent: list[int] = []
    real = agent.client.scan_report

    def counting(scan, claim, page, found, final=False, error=None):
        sent.append(len(found))
        return real(scan, claim, page, found, final, error)
    agent.client.scan_report = counting
    scan = _scan(client)
    assert agent.once() is True
    assert sent == [1, 1, 1] and _scan_now(client, scan["id"])["found"] == 3


def test_a_gguf_header_hint_survives_the_paged_report(world, monkeypatch):
    from test_gguf import model

    client, _, roots = world
    monkeypatch.setattr(dispatch, "SCAN_PAGE_FILES", 1)
    agent = _ready(client, roots)
    for name in ("a", "b"):
        _put(roots["flash"], f"stuff/{name}", {f"{name}-Q4.gguf": model(name=f"Model {name}")})
    _put(roots["flash"], "stuff/c", {"c-Q4.gguf": b"not gguf"})
    pages: list[list[dict]] = []
    real = agent.client.scan_report

    def counting(scan, claim, page, found, final=False, error=None):
        pages.append(found)
        return real(scan, claim, page, found, final, error)
    agent.client.scan_report = counting
    _scan(client)
    assert agent.once() is True
    assert [len(p) for p in pages] == [1, 1, 1]
    assert pages[0][0]["hint"]["name"] == "Model a"
    hints = {f["path"]: f["hint"] for f in _found(client)}
    assert hints["stuff/a"]["name"] == "Model a" and hints["stuff/b"]["name"] == "Model b"
    assert hints["stuff/a"]["repos"] == ["org/m-GGUF"] and hints["stuff/c"] is None


def test_a_report_without_hints_or_with_a_bad_one_is_accepted(world):
    """A protocol 3 agent from before hints sends none; a malformed hint is dropped and the
    found model kept."""
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    plain = {"path": "org/a", "key": "Q4", "layout": "owner-repo", "format": "gguf",
             "files": [["a-Q4.gguf", 1]]}
    bad = plain | {"path": "org/b", "files": [["b-Q4.gguf", 1]],
                   "hint": {"name": 5, "repos": ["../x", "org/ok"], "file_type": "Q4_K_M\n"}}
    worse = plain | {"path": "org/c", "files": [["c-Q4.gguf", 1]], "hint": "nonsense"}
    r = client.post(f"/api/agent/scans/{desc['scan']}/report", headers=_auth(token),
                    json={"claim": desc["claim"], "page": 0, "found": [plain, bad, worse],
                          "final": True})
    assert r.status_code == 200, r.text
    hints = {f["path"]: f["hint"] for f in _found(client)}
    assert hints == {"org/a": None, "org/c": None,
                     "org/b": {"name": None, "basename": None, "file_type": "Q4_K_M",
                               "quantized_by": None, "repos": ["org/ok"]}}


def test_a_scan_report_page_over_the_bound_or_unsafe_is_refused(world):
    from modelharbor.agent.spec import SCAN_PAGE_MAX

    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    big = {"path": "org/m", "key": "Q4", "layout": "owner-repo", "format": "gguf",
           "files": [[f"f{i}.gguf", 1] for i in range(SCAN_PAGE_MAX + 1)]}
    url = f"/api/agent/scans/{desc['scan']}/report"
    r = client.post(url, headers=_auth(token),
                    json={"claim": desc["claim"], "page": 0, "found": [big]})
    assert r.status_code == 413
    bad = {"path": "../outside", "key": "Q4", "layout": "folder", "format": "gguf",
           "files": [["m.gguf", 1]]}
    r = client.post(url, headers=_auth(token),
                    json={"claim": desc["claim"], "page": 0, "found": [bad]})
    assert r.status_code == 422


def test_a_scan_waits_while_a_job_holds_a_folder_on_its_tier(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _claimed(client, token, roots)  # a copy to ssd is running
    _scan(client, "ssd")
    assert client.post("/api/agent/scans/claim", headers=_auth(token)).status_code == 204


def test_cancelling_a_host_agent_import_while_hashing_moves_nothing(world, monkeypatch):
    from modelharbor.agent import transfer

    client, _, roots = world
    agent = _ready(client, roots)
    _entry()
    _put(roots["flash"], "org/m", GGUF)
    _scan(client)
    agent.once()
    before = _files(roots["flash"])
    job = client.post(f"/api/found/{_found(client)[0]['id']}/import", json={}).json()["job"]
    real = transfer.sha256_of

    def hashing(path):
        client.post(f"/api/jobs/{job['id']}/cancel")
        return real(path)
    monkeypatch.setattr(transfer, "sha256_of", hashing)
    assert agent.once() is True
    assert _jobs(client)[-1][2] == "cancelled"
    assert _files(roots["flash"]) == before
    assert _copies(client) == {} and _found(client)[0]["state"] == "new"


def test_an_expired_import_lease_returns_the_found_model_and_a_late_finish_is_kept(world):
    client, settings, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    _entry()
    _put(roots["flash"], "org/m", GGUF)
    _scan(client)
    agent.once()
    client.post(f"/api/found/{_found(client)[0]['id']}/import", json={})
    r = client.post("/api/agent/jobs/claim", json={}, headers=_auth(token))
    spec = r.json()["spec"]
    assert spec["op"] == "import" and spec["source"] == {"tier": "flash", "dir": "org/m"}
    assert spec["on_disk"] == {"m-Q4.gguf": "m-Q4.gguf", "config.json": "config.json"}
    with new_session() as session:
        dispatch.expire(session, settings,
                        utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1))
    assert _found(client)[0]["state"] == "new"
    assert _copies(client) == {"flash": "partial"}
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                    json={"claim": spec["claim"], "result": {"status": "done"}})
    assert r.status_code == 200 and r.json()["state"] == "done"
    assert _copies(client) == {"flash": "verified"} and _found(client)[0]["state"] == "imported"


def test_an_import_refuses_a_link_that_leads_out_of_the_tier(tmp_path):
    from modelharbor.agent.transfer import FileSpec, TransferError, import_verified

    outside = tmp_path / "elsewhere" / "m-Q4.gguf"
    outside.parent.mkdir()
    outside.write_bytes(b"q" * 10)
    root = tmp_path / "tier"
    found = root / "org" / "m"
    found.mkdir(parents=True)
    try:
        (found / "m-Q4.gguf").symlink_to(outside)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"this platform cannot create a symlink here: {e}")
    spec = [FileSpec("m-Q4.gguf", 10, hashlib.sha256(b"q" * 10).hexdigest())]
    with pytest.raises(TransferError, match="outside the tier root"):
        import_verified(found, root / "hf" / "org" / "m", spec, {}, root)
    assert outside.read_bytes() == b"q" * 10 and (found / "m-Q4.gguf").is_symlink()
    assert not (root / "hf").exists()


# ------------------------------------------------------------------ review fixes (PR 46)
def test_more_found_models_than_a_page_holds_are_split_by_count_too(world):
    from modelharbor.agent.spec import SCAN_PAGE_MODELS

    client, _, roots = world
    agent = _ready(client, roots)
    for i in range(SCAN_PAGE_MODELS + 1):  # single-file models: far under the file bound
        _put(roots["flash"], f"m{i:03d}", {f"m{i:03d}-Q4.gguf": b"q"})
    sent: list[int] = []
    real = agent.client.scan_report

    def counting(scan, claim, page, found, final=False, error=None):
        sent.append(len(found))
        return real(scan, claim, page, found, final, error)
    agent.client.scan_report = counting
    scan = _scan(client)
    assert agent.once() is True
    assert sent == [SCAN_PAGE_MODELS, 1]
    done = _scan_now(client, scan["id"])
    assert (done["state"], done["found"]) == ("done", SCAN_PAGE_MODELS + 1)


def _page(name: str) -> dict:
    return {"path": f"org/{name}", "key": "Q4", "layout": "owner-repo", "format": "gguf",
            "files": [[f"{name}-Q4.gguf", 10]]}


def test_scan_flags_nonportable_paths_and_import_refuses_them_individually(world):
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    rows = [_page("valid"), _page("aux"), _page("bad") | {"extras": [["file:stream", 5]]}]
    report = client.post(f"/api/agent/scans/{desc['scan']}/report", headers=_auth(token),
                         json={"claim": desc["claim"], "page": 0, "found": rows, "final": True})
    assert report.status_code == 200, report.text
    found = {f["path"]: f for f in _found(client)}
    assert not found["org/valid"]["filename_problem"]
    for path, bad in [("org/aux", "org/aux"), ("org/bad", "file:stream")]:
        f = found[path]
        assert bad in f["filename_problem"]
        for choice in ({}, {"local": True}):
            refused = client.post(f"/api/found/{f['id']}/import", json=choice)
            assert refused.status_code == 422 and bad in refused.json()["detail"]
    refused = client.post(f"/api/found/{found['org/valid']['id']}/import",
                          json={"local": True, "name": "COM1.bin"})
    assert refused.status_code == 422 and "reserved" in refused.json()["detail"]
    assert not client.get("/api/catalog/artifacts").json()


def test_a_repeated_scan_page_is_kept_once_and_a_skipped_one_is_refused(world):
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    url = f"/api/agent/scans/{desc['scan']}/report"

    def send(page, found, final=False):
        return client.post(url, headers=_auth(token), json={
            "claim": desc["claim"], "page": page, "found": found, "final": final})
    assert send(0, [_page("a")]).status_code == 200
    assert send(0, [_page("a")]).status_code == 200  # its answer was lost: sent again
    assert send(2, [_page("c")]).status_code == 409  # page 1 never came
    r = send(1, [_page("b")], final=True)
    assert r.status_code == 200 and r.json()["state"] == "done"
    assert _scan_now(client, desc["scan"])["found"] == 2
    assert sorted(f["path"] for f in _found(client)) == ["org/a", "org/b"]
    # The final page sent again after it was recorded is acknowledged, not recorded twice.
    r = send(1, [_page("b")], final=True)
    assert r.status_code == 200 and r.json() == {"cancel": False, "state": "done"}
    assert len(_found(client)) == 2


def _claimed_import(client, roots) -> tuple[str, dict]:
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    _entry()
    _put(roots["flash"], "org/m", GGUF)
    _scan(client)
    agent.once()
    client.post(f"/api/found/{_found(client)[0]['id']}/import", json={})
    r = client.post("/api/agent/jobs/claim", json={}, headers=_auth(token))
    assert r.status_code == 200 and r.json()["spec"]["op"] == "import", r.text
    return token, r.json()["spec"]


def test_an_import_cancelled_while_its_agent_stops_returns_the_found_model(world):
    client, _, roots = world
    token, spec = _claimed_import(client, roots)
    assert client.post(f"/api/jobs/{spec['job']}/cancel").status_code == 200
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token), json={
        "claim": spec["claim"], "result": {"status": "released", "reason": "the agent stopped"}})
    assert r.json()["state"] == "cancelled"
    assert _found(client)[0]["state"] == "new" and _copies(client) == {}


def test_an_ordinary_release_of_an_import_queues_it_again(world):
    client, _, roots = world
    token, spec = _claimed_import(client, roots)
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token), json={
        "claim": spec["claim"], "result": {"status": "released", "reason": "the agent stopped"}})
    assert r.json()["state"] == "queued"
    assert _found(client)[0]["state"] == "importing"  # its job will run again
    assert _copies(client) == {"flash": "transferring"}


def test_every_other_end_of_an_import_leaves_the_found_model_actionable(world):
    client, _, roots = world
    token, spec = _claimed_import(client, roots)
    # Failed on the agent.
    client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                json={"claim": spec["claim"], "result": {"status": "failed", "reason": "x"}})
    assert _found(client)[0]["state"] == "new" and _copies(client) == {}
    # Cancelled while queued.
    found_id = _found(client)[0]["id"]
    job = client.post(f"/api/found/{found_id}/import", json={}).json()["job"]
    assert client.post(f"/api/jobs/{job['id']}/cancel").json()["state"] == "cancelled"
    assert _found(client)[0]["state"] == "new" and _copies(client) == {}
    # Cancelling, then the agent restarts: its hello ends the job as cancelled.
    job = client.post(f"/api/found/{found_id}/import", json={}).json()["job"]
    claimed = client.post("/api/agent/jobs/claim", json={}, headers=_auth(token)).json()["spec"]
    assert claimed["job"] == job["id"]
    client.post(f"/api/jobs/{job['id']}/cancel")
    _host(client, token, roots).hello()
    assert _found(client)[0]["state"] == "new" and _copies(client) == {}
