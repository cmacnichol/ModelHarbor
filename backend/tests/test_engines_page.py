"""The Engines page (issue 139): every engine the agents watch, grouped by host, from what
the agents reported. Read only: the service never polls an engine."""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select

from modelharbor.agent import engines as engine_io
from modelharbor.agent.engines import Engine
from modelharbor.agent.spec import PROTOCOL
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Artifact,
    Copy,
    CopyState,
    EngineStatus,
    Tier,
)
from modelharbor.config import EngineConfig, Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers import engines


@pytest.fixture
def client(tmp_path):
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="ai-01",
                                   root="/opt/ai/models", budget_gb=1)])
    s.llm.enabled = False
    return TestClient(create_app(s))


def _agent(client, name: str, engines: list[dict] | None = None) -> str:
    r = client.post("/api/agents", json={"name": name})
    assert r.status_code == 201, r.text
    token = r.json()["token"]
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": PROTOCOL, "engines": engines or []})
    assert r.status_code == 200, r.text
    return token


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _report(client, token: str, *engines: dict) -> None:
    r = client.post("/api/agent/engines", headers=_auth(token),
                    json={"engines": list(engines), "interval_s": 15})
    assert r.status_code == 204, r.text


def _artifact(alias: str = "chat-small") -> int:
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        art = Artifact(alias=alias, repo=f"org/{alias}", format="gguf", revision="a" * 40,
                       total_bytes=1)
        session.add(Copy(artifact=art, tier=tier, path=f"hf/org/{alias}",
                         state=CopyState.verified))
        session.commit()
        return art.id


def _page(client) -> dict:
    r = client.get("/api/engines")
    assert r.status_code == 200, r.text
    return r.json()


def _engine(page: dict, host: str, name: str) -> dict:
    group = next(h for h in page["hosts"] if h["host"] == host)
    return next(e for e in group["engines"] if e["name"] == name)


LLAMA = {"name": "llama", "type": "llama-server", "url": "http://127.0.0.1:8002",
         "activity": "api", "loads": "at-start",
         "models": [{"model": "chat-small.gguf", "tier": "ssd", "dir": "hf/org/chat-small",
                     "loaded": True, "busy": True}]}


def test_engines_are_grouped_by_host(client):
    art = _artifact()
    a = _agent(client, "ai-01")
    b = _agent(client, "workstation")
    _report(client, a, LLAMA, {"name": "omlx", "type": "omlx",
                               "url": "http://127.0.0.1:8001", "activity": "api"})
    _report(client, b, {"name": "lmstudio", "type": "lm-studio",
                        "url": "http://127.0.0.1:1234", "activity": "api"})
    _agent(client, "no-engines")
    page = _page(client)
    assert [(h["host"], [e["name"] for e in h["engines"]]) for h in page["hosts"]] == [
        ("ai-01", ["llama", "omlx"]), ("workstation", ["lmstudio"])]
    assert all(h["agent_status"] == "active" for h in page["hosts"])
    llama = _engine(page, "ai-01", "llama")
    assert llama["status"] == "reachable" and llama["type"] == "llama-server"
    assert llama["url"] == "http://127.0.0.1:8002" and llama["activity"] == "api"
    assert llama["loads"] == "at-start" and llama["seen"] and llama["answered"]
    # Loaded models mapped to their artifacts, and the active engine profile its
    # report made: the in-use guard's own rows.
    assert llama["models"] == [{"model": "chat-small.gguf", "artifact_id": art,
                                "artifact": "chat-small", "loaded": True, "busy": True,
                                "backend": None, "past_front_door": False}]
    assert llama["profile"] == {"name": "reported", "artifact_id": art,
                                "artifact": "chat-small"}
    assert page["stale_after_s"] == engines.STALE_INTERVALS * page["engine_interval_s"]


def test_the_page_changes_nothing(client):
    token = _agent(client, "ai-01")
    _report(client, token, LLAMA)
    with new_session() as session:
        before = [(r.engine, r.seen) for r in session.scalars(select(EngineStatus))]
    _page(client)
    with new_session() as session:
        assert [(r.engine, r.seen) for r in session.scalars(select(EngineStatus))] == before


def test_an_engine_whose_agent_stops_reporting_is_stale(client):
    _artifact()
    token = _agent(client, "ai-01")
    _report(client, token, LLAMA)
    with new_session() as session:
        row = session.scalars(select(EngineStatus)).one()
        row.seen -= dt.timedelta(hours=1)
        session.commit()
    llama = _engine(_page(client), "ai-01", "llama")
    # Stale, and its last report still stands (fail safe): the model is still shown.
    assert llama["status"] == "stale" and llama["models"][0]["loaded"]


def test_stale_after_three_missed_intervals():
    now = dt.datetime(2026, 12, 13, 12, 0, tzinfo=dt.UTC)
    at = lambda s: now - dt.timedelta(seconds=s)  # noqa: E731
    assert engines.status(at(45), True, now, 15) == "reachable"
    assert engines.status(at(46), True, now, 15) == "stale"
    assert engines.status(at(10), False, now, 15) == "not reachable"
    assert engines.status(None, True, now, 15) == "not reported"


def test_an_unreachable_engine_says_so_and_keeps_its_models(client):
    _artifact()
    token = _agent(client, "ai-01")
    _report(client, token, LLAMA)
    _report(client, token, {"name": "llama", "type": "llama-server", "reachable": False,
                            "url": "http://127.0.0.1:8002", "activity": "api",
                            "error": "ConnectError: connection refused"})
    llama = _engine(_page(client), "ai-01", "llama")
    assert llama["status"] == "not reachable"
    assert llama["error"] == "ConnectError: connection refused"
    assert llama["answered"] and llama["seen"] >= llama["answered"]
    assert llama["models"][0]["artifact"] == "chat-small"


def test_a_missing_ui_url_is_no_link(client):
    token = _agent(client, "ai-01")
    _report(client, token, LLAMA)
    assert _engine(_page(client), "ai-01", "llama")["ui_url"] is None


def test_the_link_is_the_configured_ui_url_only(client):
    token = _agent(client, "ai-01")
    _report(client, token, {**LLAMA, "ui_url": "https://llama.example.lan/"},
            {"name": "omlx", "type": "omlx", "url": "http://127.0.0.1:8001",
             "ui_url": "javascript:alert(1)"},
            {"name": "swap", "type": "llama-swap", "url": "http://127.0.0.1:8080",
             "ui_url": "https://swap.example.lan/" + "x" * 600})
    page = _page(client)
    assert _engine(page, "ai-01", "llama")["ui_url"] == "https://llama.example.lan/"
    # Not a web address, or too long to keep whole: no link rather than a wrong one.
    assert _engine(page, "ai-01", "omlx")["ui_url"] is None
    assert _engine(page, "ai-01", "swap")["ui_url"] is None
    # The engine URL the agent reads is never offered as the link.
    _report(client, token, {**LLAMA})
    assert _engine(_page(client), "ai-01", "llama")["ui_url"] is None


def test_an_engine_listed_but_not_reported_yet(client):
    _agent(client, "ai-01", engines=[{"name": "splash", "type": "splash",
                                      "url": "http://127.0.0.1:8000",
                                      "ui_url": "http://192.0.2.20:8000/ui"}])
    splash = _engine(_page(client), "ai-01", "splash")
    assert splash["status"] == "not reported" and splash["configured"]
    assert splash["url"] == "http://127.0.0.1:8000"
    assert splash["ui_url"] == "http://192.0.2.20:8000/ui"
    assert splash["models"] == [] and splash["profile"] is None


def test_removing_an_agent_removes_its_engines_from_the_page(client):
    token = _agent(client, "ai-01")
    _report(client, token, LLAMA)
    agent_id = client.get("/api/agents").json()["agents"][0]["id"]
    assert client.delete(f"/api/agents/{agent_id}").status_code == 204
    assert _page(client)["hosts"] == []
    with new_session() as session:
        assert session.scalars(select(EngineStatus)).all() == []


def test_the_local_agents_engines_are_their_own_host(tmp_path):
    s = Settings(database_url=database_url(tmp_path),
                 engines=[EngineConfig(name="lmstudio", type="lm-studio",
                                       url="http://127.0.0.1:1234",
                                       ui_url="http://127.0.0.1:1234")])
    s.llm.enabled = False
    client = TestClient(create_app(s))
    with new_session() as session:
        engines.record(session, None, "local", [engines.EngineReport.from_dict(
            {"name": "lmstudio", "type": "lm-studio", "url": "http://127.0.0.1:1234",
             "ui_url": "http://127.0.0.1:1234", "activity": "api", "models": []})], 15)
    page = _page(client)
    assert [h["host"] for h in page["hosts"]] == ["local"]
    e = _engine(page, "local", "lmstudio")
    assert e["status"] == "reachable" and e["configured"]
    assert e["ui_url"] == "http://127.0.0.1:1234" and page["hosts"][0]["agent_id"] is None


# ------------------------------------------------- an engine its agent no longer lists
OMLX = {"name": "omlx", "type": "omlx", "url": "http://127.0.0.1:8001", "activity": "api",
        "models": []}
LISTED = [{"name": "omlx", "type": "omlx"}, {"name": "llama", "type": "llama-server"}]


def _guarded(art: int) -> bool:
    from modelharbor.tiers.state import in_use_ids
    with new_session() as session:
        return art in in_use_ids(session)


def _refusals(client, art: int) -> list:
    r = client.get(f"/api/catalog/artifacts/{art}/removal")
    assert r.status_code == 200, r.text
    return r.json()["refusals"]


def test_an_engine_removed_from_agent_yml_stops_guarding(client):
    """Issue 178: an engine taken out of agent.yml kept its last report, and its model
    stayed in use forever. The agent's next hello no longer lists it: its report goes."""
    from modelharbor.catalog.models import EngineProfile, EngineState
    art = _artifact()
    token = _agent(client, "ai-01", engines=LISTED)
    _report(client, token, OMLX, LLAMA)
    assert _guarded(art) and _refusals(client, art)

    # llama stopped and taken out of agent.yml; the agent restarts, says hello, reports.
    _report(client, token, OMLX, {"name": "llama", "type": "llama-server",
                                  "reachable": False})
    assert _guarded(art)   # still listed: not answering keeps guarding (fail safe)
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": PROTOCOL, "engines": LISTED[:1]})
    assert r.status_code == 200, r.text
    _report(client, token, OMLX)

    assert not _guarded(art)
    assert _refusals(client, art) == []
    a = next(x for x in client.get("/api/catalog/artifacts").json() if x["id"] == art)
    assert not a["loaded_on"] and not a["in_use"]
    page = _page(client)
    assert [e["name"] for e in page["hosts"][0]["engines"]] == ["omlx"]
    assert client.get("/api/agents").json()["agents"][0]["engines"] == []
    with new_session() as session:
        assert {r.engine for r in session.scalars(select(EngineStatus))} == {"omlx"}
        assert not session.scalars(select(EngineState).where(
            EngineState.engine == "llama")).all()
        assert not session.scalars(select(EngineProfile).where(
            EngineProfile.engine == "llama")).all()


def test_a_hello_that_still_lists_a_silent_engine_keeps_its_report(client):
    """The fail-safe rule stands: an engine its agent still lists keeps guarding while it
    does not answer, across a restart of the agent."""
    art = _artifact()
    token = _agent(client, "ai-01", engines=LISTED)
    _report(client, token, OMLX, LLAMA)
    _report(client, token, OMLX, {"name": "llama", "type": "llama-server",
                                  "reachable": False})
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": PROTOCOL, "engines": LISTED})
    assert r.status_code == 200, r.text
    assert _guarded(art) and _refusals(client, art)
    assert _engine(_page(client), "ai-01", "llama")["status"] == "not reachable"


def test_a_hello_with_no_engines_drops_every_engine_report(client):
    art = _artifact()
    token = _agent(client, "ai-01", engines=LISTED[1:])
    _report(client, token, LLAMA)
    assert _guarded(art)
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": PROTOCOL, "engines": []})
    assert r.status_code == 200, r.text
    assert not _guarded(art) and _page(client)["hosts"] == []


def test_a_refused_hello_drops_no_engine_report(client):
    """A hello the service refuses for its protocol keeps nothing it says, so it does not
    say which engines the agent watches either."""
    from modelharbor.catalog.models import EngineState
    _artifact()
    token = _agent(client, "ai-01", engines=LISTED[1:])
    _report(client, token, LLAMA)
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": 4, "engines": []})
    assert r.status_code == 426
    # Kept; whether a refused agent's reports count is issue 153's rule, not this one's.
    with new_session() as session:
        assert session.scalars(select(EngineState)).all()


def test_an_engine_removed_from_harbor_yml_stops_guarding_for_the_local_agent(tmp_path):
    """The local agent's engines are `engines` in harbor.yml: an engine no longer there
    loses its last report on the worker's next pass, as for a host agent's hello."""
    from modelharbor.agent.local import Worker
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="ai-01",
                                   root="/opt/ai/models", budget_gb=1)],
                 engines=[EngineConfig(name="omlx", type="omlx", url="http://127.0.0.1:1")])
    s.llm.enabled = False
    client = TestClient(create_app(s))
    art = _artifact()
    with new_session() as session:
        engines.record(session, None, "local", [engines.EngineReport.from_dict(LLAMA)], 15)
    assert _guarded(art)
    worker = Worker(s)
    with new_session() as session:
        worker.watch_engines(session)
    assert not _guarded(art)
    assert [e["name"] for e in _page(client)["hosts"][0]["engines"]] == ["omlx"]

    # With no engine configured at all, the last ones go too.
    with new_session() as session:
        engines.record(session, None, "local", [engines.EngineReport.from_dict(LLAMA)], 15)
    s.engines = []
    with new_session() as session:
        Worker(s).watch_engines(session)
    assert not _guarded(art) and _page(client)["hosts"] == []


# ------------------------------------------------------------------ the agent side
def test_the_agent_reports_the_engine_endpoint():
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    http = httpx.Client(transport=httpx.MockTransport(down))
    with_ui = Engine.from_dict({"name": "llama", "type": "llama-server",
                                "url": "http://127.0.0.1:8002/",
                                "ui_url": " http://127.0.0.1:8002/ "})
    r = engine_io.read(with_ui, {}, http)
    assert not r["reachable"]
    assert (r["url"], r["ui_url"], r["activity"]) == (
        "http://127.0.0.1:8002", "http://127.0.0.1:8002/", "api")
    without = Engine.from_dict({"name": "llama", "type": "llama-server",
                                "url": "http://127.0.0.1:8002"})
    assert engine_io.read(without, {}, http)["ui_url"] is None


def test_an_engine_behind_a_front_door_says_so(client):
    """From its entry in agent.yml, before its first report too; the agent sends the name
    with each report, where the in-use guard reads it."""
    entry = {"name": "omlx", "type": "omlx", "url": "http://127.0.0.1:8001",
             "front_door": "berth"}
    _agent(client, "ai-01", [entry, {"name": "llama", "type": "llama-server",
                                     "url": "http://127.0.0.1:8002"}])
    page = _page(client)
    assert _engine(page, "ai-01", "omlx")["front_door"] == "berth"
    assert _engine(page, "ai-01", "llama")["front_door"] is None
    answer = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
    with httpx.Client(transport=answer) as http:
        sent = engine_io.read_all([entry], {}, http)[0]
    assert sent["reachable"] and sent["front_door"] == "berth"
    assert engines.EngineReport.from_dict(sent).front_door == "berth"


# ------------------------------------------------------------------ what an engine can say
CAN = {"version": 1, "can": {"loaded": True, "busy": True, "requests": False, "tokens": True}}


def test_what_an_engine_supports_and_does_not(client):
    """Unsupported is said by the agent. What it does not name is not known, and neither is
    anything from an agent that sends no capability report."""
    token = _agent(client, "ai-01")
    _report(client, token, {**LLAMA, "capabilities": CAN},
            {"name": "old", "type": "omlx", "url": "http://127.0.0.1:8001"})
    page = _page(client)
    assert _engine(page, "ai-01", "llama")["capabilities"] == {
        "version": 1, "supported": ["loaded", "busy", "tokens"], "unsupported": ["requests"]}
    assert _engine(page, "ai-01", "old")["capabilities"] is None

    # No answer says nothing new: the last ones stay, as its models do.
    _report(client, token, {**LLAMA, "models": [], "reachable": False, "error": "refused"})
    assert _engine(_page(client), "ai-01", "llama")["capabilities"]["unsupported"] == ["requests"]
    # An answer without them (an agent put back to an older version) does.
    _report(client, token, LLAMA)
    assert _engine(_page(client), "ai-01", "llama")["capabilities"] is None


@pytest.mark.parametrize("capabilities", [
    "all", [], {}, {"version": 2, "can": {"busy": True}}, {"version": True, "can": {}},
    {"version": 1}, {"version": 1, "can": ["busy"]}])
def test_a_capability_report_it_cannot_read_is_not_known(client, capabilities):
    token = _agent(client, "ai-01")
    _report(client, token, {**LLAMA, "capabilities": capabilities})
    llama = _engine(_page(client), "ai-01", "llama")
    assert llama["capabilities"] is None
    assert llama["status"] == "reachable" and llama["models"][0]["loaded"]


def test_a_capability_it_does_not_know_is_left_out(client):
    token = _agent(client, "ai-01")
    _report(client, token, {**LLAMA, "capabilities": {
        "version": 1, "can": {"busy": True, "teleport": True, "tokens": "yes"}}})
    assert _engine(_page(client), "ai-01", "llama")["capabilities"] == {
        "version": 1, "supported": ["busy"], "unsupported": []}


def test_another_engine_under_the_same_name_starts_over(client):
    token = _agent(client, "ai-01")
    _report(client, token, {**LLAMA, "capabilities": CAN})
    _report(client, token, {"name": "llama", "type": "omlx", "reachable": False,
                            "url": "http://127.0.0.1:8001"})
    assert _engine(_page(client), "ai-01", "llama")["capabilities"] is None


def test_the_agent_and_the_service_name_capabilities_alike():
    answer = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
    with httpx.Client(transport=answer) as http:
        sent = engine_io.read(Engine.from_dict(
            {"name": "o", "type": "omlx", "url": "http://127.0.0.1:8001"}), {}, http)
    assert engines.capabilities(sent["capabilities"]) == sent["capabilities"]


def test_a_model_shows_the_engine_that_runs_it(client):
    _artifact()
    token = _agent(client, "ai-01")
    model = LLAMA["models"][0]
    _report(client, token,
            {**LLAMA, "models": [{**model, "backend": "llama-server"}]},
            {**LLAMA, "name": "omlx", "type": "omlx", "models": [model]},
            {**LLAMA, "name": "bad", "models": [{**model, "backend": {"a": 1}}]})
    page = _page(client)
    assert [_engine(page, "ai-01", n)["models"][0]["backend"]
            for n in ("llama", "omlx", "bad")] == ["llama-server", None, None]


@pytest.mark.parametrize("entry,owner", [
    ({"type": "berth", "loads": "itself"}, "engine"),
    ({"type": "omlx", "loads": "itself"}, "engine"),
    ({"type": "omlx", "loads": "itself", "front_door": "berth"}, "front_door"),
    ({"type": "llama-server", "loads": "at-start", "front_door": "berth"}, "front_door"),
    ({"type": "llama-server", "loads": "at-start"}, "host"),
    ({"type": "llama-server"}, None),
])
def test_who_loads_and_unloads_an_engines_models(client, entry, owner):
    _agent(client, "ai-01", [{"name": "e", "url": "http://127.0.0.1:8001", **entry}])
    assert _engine(_page(client), "ai-01", "e")["lifecycle_owner"] == owner


# ------------------------------------------------------------------ client access
def test_an_engine_that_answers_its_agent_is_not_open_to_clients(client):
    """Only the configuration says which address clients may use. Neither a loopback read
    that works nor anything in a report does."""
    token = _agent(client, "ai-01", [{"name": "llama", "type": "llama-server",
                                      "url": "http://127.0.0.1:8002"}])
    _report(client, token, {**LLAMA, "ui_url": "https://llama.example.lan/",
                            "client_url": "http://127.0.0.1:8002/v1",
                            "restrictions": "none"})
    llama = _engine(_page(client), "ai-01", "llama")
    assert llama["status"] == "reachable" and llama["url"] == "http://127.0.0.1:8002"
    assert llama["client_url"] is None and llama["restrictions"] is None


def test_client_access_is_shown_as_configured(client):
    base = {"type": "omlx", "url": "http://127.0.0.1:8001"}
    _agent(client, "ai-01", [
        {**base, "name": "open", "client_url": "https://omlx.example.lan/v1",
         "restrictions": "Local network only"},
        {**base, "name": "script", "client_url": "javascript:alert(1)"},
        {**base, "name": "login", "client_url": "https://me:secret@omlx.example.lan/v1"},
        {**base, "name": "query", "client_url": "https://omlx.example.lan/v1?key=secret"},
        {**base, "name": "long", "restrictions": "x" * 5000}])
    page = _page(client)
    shown = _engine(page, "ai-01", "open")
    assert (shown["client_url"], shown["restrictions"]) == (
        "https://omlx.example.lan/v1", "Local network only")
    assert shown["status"] == "not reported"       # configured is not the same as working
    assert [_engine(page, "ai-01", n)["client_url"] for n in ("script", "login", "query")] \
        == [None, None, None]
    assert len(_engine(page, "ai-01", "long")["restrictions"]) <= 300


def test_the_local_agents_engines_take_the_same_keys(tmp_path):
    entry = EngineConfig(name="omlx", type="omlx", url="http://127.0.0.1:8001",
                         client_url="https://omlx.example.lan/v1", restrictions="LAN only")
    s = Settings(database_url=database_url(tmp_path), engines=[entry])
    s.llm.enabled = False
    omlx = _engine(_page(TestClient(create_app(s))), "local", "omlx")
    assert (omlx["client_url"], omlx["restrictions"]) == ("https://omlx.example.lan/v1",
                                                          "LAN only")


def test_an_engine_behind_a_front_door_shows_the_front_doors_client_access(client):
    """Clients connect to the front door, so its entry says where and who (issue 387). The
    engine's own `client_url` would lead them past it, also when the front door's entry has
    none. The front door may be named by the entry or, without that, by the last report."""
    own = {"type": "omlx", "url": "http://127.0.0.1:8001",
           "client_url": "https://omlx.example.lan/v1", "restrictions": "Direct"}
    door = {"type": "berth", "url": "http://127.0.0.1:8767"}
    token = _agent(client, "ai-01", [
        {**own, "name": "behind", "front_door": "berth"},
        {**own, "name": "reported"},
        {**own, "name": "bare", "front_door": "quiet"},
        {**own, "name": "alone"},
        {**door, "name": "berth", "client_url": "https://berth.example.lan/v1",
         "restrictions": "Local network only"},
        {**door, "name": "quiet"}])
    _report(client, token, {"name": "reported", "type": "omlx", "reachable": True,
                            "front_door": "berth", "models": []})
    page = _page(client)

    def access(name):
        engine = _engine(page, "ai-01", name)
        return engine["client_url"], engine["restrictions"]

    berth = ("https://berth.example.lan/v1", "Local network only")
    assert access("behind") == access("reported") == access("berth") == berth
    assert access("bare") == (None, None)
    assert access("alone") == ("https://omlx.example.lan/v1", "Direct")
