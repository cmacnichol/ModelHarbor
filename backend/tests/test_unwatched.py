"""The serving tier is unwatched while no agent that works on it lists an engine and no agent
lists a front door (issue 309): what the engines there have loaded is then not known, and the
Engines page, the Library, the removal preview, MCP and `check` say so. It holds back nothing."""

from __future__ import annotations

import asyncio
import json

import pytest
import yaml
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select

from modelharbor.agent.config import load_config
from modelharbor.agent.spec import PROTOCOL
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    EngineProfile,
    Tier,
    TransferJob,
)
from modelharbor.config import EngineConfig, Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.tiers.jobs import current_proposal

LLAMA = {"name": "llama", "type": "llama-server", "url": "http://127.0.0.1:8002"}
BERTH = {"name": "berth", "type": "berth", "url": "http://127.0.0.1:8767"}


class World:
    def __init__(self, tmp_path):
        self.settings = Settings(database_url=database_url(tmp_path), tiers=[
            TierConfig(name="ssd", level=1, role="serving", host="ai-01", budget_gb=100),
            TierConfig(name="flash", level=2, role="ready", host="nas", budget_gb=100)])
        self.settings.llm.enabled = False
        self.client = TestClient(create_app(self.settings))
        self.tokens: dict[str, str] = {}

    def agent(self, name: str, tiers=("ssd",), engines=(), read_only: bool = False,
              hello: bool = True) -> None:
        r = self.client.post("/api/agents", json={"name": name})
        assert r.status_code == 201, r.text
        self.tokens[name] = r.json()["token"]
        if hello:
            self.hello(name, tiers, engines, read_only)

    def hello(self, name: str, tiers=("ssd",), engines=(), read_only: bool = False,
              protocol: int = PROTOCOL) -> int:
        info = {t: {"root": "/opt/ai", "folder": "models", "path": "/opt/ai/models",
                    "present": True, "read_only": read_only} for t in tiers}
        return self.client.post(
            "/api/agent/hello", headers={"Authorization": f"Bearer {self.tokens[name]}"},
            json={"protocol": protocol, "tiers": info,
                  "engines": list(engines)}).status_code

    def tier(self, name: str = "ssd", **values) -> None:
        with new_session() as session:
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            for key, value in values.items():
                setattr(tier, key, value)
            session.commit()

    def agent_id(self, name: str) -> int:
        with new_session() as session:
            return session.scalars(select(Agent.id).where(Agent.name == name)).one()

    def unwatched(self) -> dict | None:
        r = self.client.get("/api/engines")
        assert r.status_code == 200, r.text
        return r.json()["unwatched"]

    def model(self, alias: str, on=("ssd", "flash"), state=CopyState.verified) -> int:
        with new_session() as session:
            art = Artifact(alias=alias, repo=f"org/{alias}", format="gguf", revision="a" * 40,
                           total_bytes=10)
            for name in on:
                tier = session.scalars(select(Tier).where(Tier.name == name)).one()
                session.add(Copy(artifact=art, tier=tier, path=f"hf/org/{alias}", state=state))
            session.add(art)
            session.commit()
            return art.id

    def shown(self, alias: str) -> dict:
        return next(a for a in self.client.get("/api/catalog/artifacts").json()
                    if a["alias"] == alias)

    def removal(self, artifact_id: int) -> dict:
        r = self.client.get(f"/api/catalog/artifacts/{artifact_id}/removal")
        assert r.status_code == 200, r.text
        return r.json()

    def call(self, tool: str, **args):
        out = asyncio.run(build(self.client).call_tool(tool, args))
        return out.structured_content.get("result", out.structured_content) \
            if out.structured_content else json.loads(out.content[0].text)


@pytest.fixture
def world(tmp_path) -> World:
    return World(tmp_path)


# ------------------------------------------------------------------ the rule
def test_an_agent_on_the_serving_tier_that_lists_no_engine(world):
    world.agent("ai-01")
    found = world.unwatched()
    assert (found["tier"], found["hosts"]) == ("ssd", ["ai-01"])
    assert "ai-01 lists no engine" in found["reason"]


def test_an_engine_listed_there_is_enough_even_if_never_reported(world):
    world.agent("ai-01", engines=[LLAMA])
    assert world.unwatched() is None


def test_a_front_door_alone_counts(world):
    world.agent("ai-01", engines=[BERTH])
    assert world.unwatched() is None


def test_a_front_door_counts_on_an_agent_with_no_tiers(world):
    world.agent("ai-01")
    world.agent("door", tiers=(), engines=[BERTH])
    assert world.unwatched() is None


def test_engines_only_on_a_host_without_the_serving_tier(world):
    world.agent("ai-01")
    world.agent("workstation", tiers=("flash",), engines=[LLAMA])
    assert world.unwatched()["hosts"] == ["ai-01"]


def test_engines_only_on_an_agent_that_maps_it_read_only(world):
    world.agent("ai-01")
    world.agent("workstation", engines=[LLAMA], read_only=True)
    assert world.unwatched()["hosts"] == ["ai-01"]


def test_read_only_set_on_the_tiers_page_does_not_count_either(world):
    world.agent("ai-01")
    world.agent("workstation", engines=[LLAMA])
    assert world.unwatched() is None
    tier = next(t for t in world.client.get("/api/tiers").json() if t["name"] == "ssd")
    r = world.client.patch(f"/api/tiers/{tier['id']}",
                           json={"read_only_agents": [world.agent_id("workstation")]})
    assert r.status_code == 200, r.text
    assert world.unwatched()["hosts"] == ["ai-01"]


def test_one_of_two_writing_agents_is_enough(world):
    world.agent("ai-01")
    world.agent("ai-02")
    assert world.unwatched()["hosts"] == ["ai-01", "ai-02"]
    assert world.hello("ai-02", engines=[LLAMA]) == 200
    assert world.unwatched() is None


def test_the_chosen_agent_works_on_it_before_it_ever_said_hello(world):
    world.agent("ai-01", hello=False)
    assert world.unwatched()["hosts"] == []   # nobody says it maps the tier
    world.tier(agent_id=world.agent_id("ai-01"))
    assert world.unwatched()["hosts"] == ["ai-01"]


def test_a_refused_agent_does_not_count(world):
    world.agent("ai-01", engines=[LLAMA, BERTH])
    assert world.unwatched() is None
    assert world.hello("ai-01", engines=[LLAMA, BERTH], protocol=1) == 426
    found = world.unwatched()
    assert found["hosts"] == [] and "no agent works on it" in found["reason"]


def test_a_revoked_agent_does_not_count(world):
    world.agent("ai-01", engines=[LLAMA, BERTH])
    r = world.client.post(f"/api/agents/{world.agent_id('ai-01')}/revoke")
    assert r.status_code == 200
    assert world.unwatched()["hosts"] == []


def test_the_local_agent_counts_only_where_it_is_ticked(world):
    world.settings.engines = [EngineConfig(**LLAMA)]
    assert world.unwatched()["hosts"] == []
    world.tier(local_agent=True)
    assert world.unwatched() is None
    world.settings.engines = []
    found = world.unwatched()
    assert found["hosts"] == ["local"] and "the local agent lists no engine" in found["reason"]


def test_a_front_door_of_the_local_agent_counts_without_a_tick(world):
    world.agent("ai-01")
    world.settings.engines = [EngineConfig(**BERTH)]
    assert world.unwatched() is None


def test_without_a_serving_tier_nothing_is_unwatched(world):
    world.tier(role="ready")
    world.model("m")
    assert world.unwatched() is None
    assert world.shown("m")["in_use_unknown"] is None


def test_the_hosts_of_the_page_stay_as_they_were(world):
    world.agent("ai-01")
    world.agent("workstation", tiers=("flash",), engines=[LLAMA])
    page = world.client.get("/api/engines").json()
    assert [h["host"] for h in page["hosts"]] == ["workstation"]


# ------------------------------------------------------------------ the Library
def test_only_a_model_on_the_serving_tier_with_no_known_use_reads_not_known(world):
    world.agent("ai-01")
    used = world.model("used")
    draft = world.model("draft")
    world.model("idle")
    world.model("cold", on=("flash",))
    world.model("gone", state=CopyState.missing)
    with new_session() as session:
        session.add(Dependency(artifact_id=used, requires_id=draft, kind=DependencyKind.draft))
        session.add(EngineProfile(name="p", engine="llama", host="ai-01", artifact_id=used,
                                  active=True))
        session.commit()
    reason = world.unwatched()["reason"]
    assert world.shown("idle")["in_use_unknown"] == reason
    assert world.shown("idle")["in_use"] == []
    for alias in ("used", "draft"):
        assert world.shown(alias)["in_use"] and world.shown(alias)["in_use_unknown"] is None
    for alias in ("cold", "gone"):
        assert world.shown(alias)["in_use"] == []
        assert world.shown(alias)["in_use_unknown"] is None
    world.hello("ai-01", engines=[LLAMA])
    assert world.shown("idle")["in_use_unknown"] is None


def test_every_route_that_returns_the_model_says_the_same(world):
    world.settings.engines = [EngineConfig(**LLAMA)]
    world.tier(local_agent=True)
    art = world.model("idle")
    patch = f"/api/catalog/artifacts/{art}"
    assert world.client.patch(patch, json={"note": "x"}).json()["in_use_unknown"] is None
    assert world.client.get("/api/catalog/by-repo/org/idle").json()[0]["in_use_unknown"] is None
    world.settings.engines = []
    reason = world.unwatched()["reason"]
    assert world.client.patch(patch, json={"note": "y"}).json()["in_use_unknown"] == reason
    assert world.client.get("/api/catalog/by-repo/org/idle").json()[0][
        "in_use_unknown"] == reason


# ------------------------------------------------------------------ it holds back nothing
def test_the_removal_preview_says_so_and_still_allows_it(world):
    world.agent("ai-01")
    art, cold = world.model("idle"), world.model("cold", on=("flash",))
    preview = world.removal(art)
    assert preview["allowed"] and preview["refusals"] == []
    assert len(preview["notes"]) == 1
    assert "not known whether idle is in use" in preview["notes"][0]
    assert world.removal(cold)["notes"] == []
    r = world.client.post(f"/api/catalog/artifacts/{art}/remove", json={"confirm": "idle"})
    assert r.status_code == 200, r.text
    with new_session() as session:
        assert {j.op for j in session.scalars(select(TransferJob).where(
            TransferJob.artifact_id == art))} == {"remove"}


def test_the_removal_preview_names_the_dependencies_that_go_with_it(world):
    world.agent("ai-01")
    art, draft = world.model("main"), world.model("draft")
    with new_session() as session:
        session.add(Dependency(artifact_id=art, requires_id=draft, kind=DependencyKind.draft))
        session.commit()
    assert "not known whether main, draft are in use" in world.removal(art)["notes"][0]


def test_the_policy_engine_proposes_the_same_either_way(world):
    """Only what is said changes: the proposal and the jobs are those of a watched tier."""
    world.agent("ai-01")
    art = world.model("idle")
    flash = next(t["id"] for t in world.client.get("/api/tiers").json() if t["name"] == "flash")
    with new_session() as session:
        session.get(Artifact, art).assigned_tier_id = flash
        session.commit()

    def proposal() -> str:
        with new_session() as session:
            return repr(current_proposal(session, 14))

    assert world.unwatched() is not None
    before = proposal()
    assert "idle" in before
    world.hello("ai-01", engines=[LLAMA])
    assert world.unwatched() is None
    assert proposal() == before


# ------------------------------------------------------------------ MCP
def test_mcp_says_in_words_that_use_is_not_known(world):
    world.agent("ai-01")
    world.model("idle")
    model = world.call("get_model", model="idle")
    assert model["in_use"] == [] and "not known" in model["in_use_note"]
    found = world.call("list_in_use")
    assert found["models"] == []
    assert "idle" in found["note"] and "not known" in found["note"]
    world.hello("ai-01", engines=[LLAMA])
    assert world.call("get_model", model="idle")["in_use_note"] is None
    assert world.call("list_in_use") == {"models": [], "note": None}


# ------------------------------------------------------------------ the agent
def test_an_agent_is_told_which_tier_serves(world):
    world.agent("ai-01")
    r = world.client.get("/api/agent/tiers",
                         headers={"Authorization": f"Bearer {world.tokens['ai-01']}"})
    assert {n: t["serving"] for n, t in r.json()["tiers"].items()} == {"ssd": True,
                                                                       "flash": False}


def _starters(client) -> dict[str, str]:
    created = client.post("/api/agents", json={"name": "ai-01"}).json()
    assert created["token"] not in created["config"]
    return {"install": client.get("/api/agents/install").json()["config"],
            "created": created["config"]}


@pytest.mark.parametrize("base", ["http://harbor.example.lan:8765", "https://harbor.example.lan"])
def test_both_starter_configs_are_the_same_and_work_once_filled_in(world, tmp_path, base):
    world.settings.allowed_hosts = ["harbor.example.lan"]
    client = TestClient(create_app(world.settings), base_url=base)
    texts = _starters(client)
    assert texts["install"].replace("<agent name>", "ai-01") == texts["created"]
    for text in texts.values():
        plain = yaml.safe_load(text)
        assert plain["service"] == base and "engines" not in plain
        assert plain.get("allow_http", False) is base.startswith("http:")
        filled = "\n".join(
            line[1:] if line.startswith(("#engines:", "#  ")) else line
            for line in text.replace("  # <tier name>:", "  ssd: /opt/ai  #").splitlines())
        path = tmp_path / "agent.yml"
        path.write_text(filled, encoding="utf-8")
        cfg = load_config(path)
        assert list(cfg.tiers) == ["ssd"]
        assert [e["type"] for e in cfg.engines] == ["berth", "llama-server"]
        assert cfg.engines[0]["key_env"] == "MODELHARBOR_BERTH_TOKEN"
        assert not any("key" in e for e in cfg.engines)
