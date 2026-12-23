"""The MCP tools of issue 247: the workloads the front doors last reported, and the transfer
statistics. Both give what the HTTP API gives, and say in words what is not known."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import socket
import subprocess

import httpx
import pytest
from databases import database_url
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from test_automation import _add, _call
from test_downloads import _make, _tiers
from test_engines_page import LLAMA, PROTOCOL, _agent, _auth, _engine, _page, _report
from test_transfer_stats import MB, T0, _job

from modelharbor.app import create_app
from modelharbor.catalog.models import Agent, Base, EngineStatus, JobState, utcnow
from modelharbor.config import EngineConfig, Settings
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.tiers import engines

BERTH = {"name": "berth", "type": "berth", "url": "http://127.0.0.1:8769", "activity": "api"}
CODING = {"name": "coding-default", "alias": "coder-large", "draft": "coder-draft"}
WRITING = {"name": "writing-quality", "alias": "chat-small", "draft": None}


@pytest.fixture
def client(tmp_path):
    return _make(tmp_path, _tiers(tmp_path))[0]


def _workloads(client) -> dict:
    return _call(build(client), "list_workloads")


def _door(client) -> dict:
    [door] = _workloads(client)["front_doors"]
    return door


def _stats(client, **args) -> dict:
    return _call(build(client), "get_transfer_stats", **args)


def _age(seconds: float, *columns: str) -> None:
    """As if the front door's report had come `seconds` ago."""
    with new_session() as session:
        row = session.scalars(select(EngineStatus).where(EngineStatus.engine == "berth")).one()
        for column in columns:
            setattr(row, column, utcnow() - dt.timedelta(seconds=seconds))
        session.commit()


# ------------------------------------------------------------------ workloads
def test_the_workloads_are_what_the_front_door_last_reported(client):
    token = _agent(client, "ai-01")
    _report(client, token, {**BERTH, "workloads": [WRITING, CODING]}, LLAMA)
    out = _workloads(client)
    assert out["note"] is None
    [door] = out["front_doors"]     # the engine beside it has no workloads to report
    assert (door["front_door"], door["host"], door["status"]) == ("berth", "ai-01", "reachable")
    assert door["workloads"] == [CODING, WRITING]
    assert "current" in door["note"] and 0 <= door["age_s"] < 60

    # The same as the API, and the same status as the Engines page and list_engines.
    page = _page(client)
    berth = _engine(page, "ai-01", "berth")
    assert door["workloads"] == berth["workloads"]["entries"]
    assert door["reported"] == berth["workloads"]["reported"] == berth["answered"]
    assert _engine(page, "ai-01", "llama")["workloads"] is None
    [host] = _call(build(client), "list_engines")
    assert {e["name"]: e["status"] for e in host["engines"]}["berth"] == door["status"]


def test_the_workloads_agree_with_what_the_library_shows_in_use(client):
    _add("chat-small")
    token = _agent(client, "ai-01")
    _report(client, token, {**BERTH, "workloads": [WRITING]})
    [art] = client.get("/api/catalog/artifacts").json()
    assert [(w["name"], w["alias"]) for w in _door(client)["workloads"]] == [
        (u["name"], art["label"]) for u in art["in_use"] if u["kind"] == "workload"]


def test_no_front_door_is_said_and_is_not_an_empty_list(client):
    nothing = _workloads(client)
    _report(client, _agent(client, "ai-01"), LLAMA)     # an engine, not a front door
    for out in (nothing, _workloads(client)):
        assert out["front_doors"] == []
        assert "No agent lists or has reported a front door" in out["note"]
        assert "does not mean there are none" in out["note"]


def test_a_front_door_that_never_reported(client):
    token = _agent(client, "ai-01", [BERTH])
    door = _door(client)
    assert door["status"] == "not reported"
    assert (door["workloads"], door["reported"], door["age_s"]) == (None, None, None)
    assert "not known" in door["note"] and "does not mean it has none" in door["note"]

    # Reported, but it did not answer: still not known.
    _report(client, token, {**BERTH, "reachable": False, "error": "refused"})
    door = _door(client)
    assert (door["status"], door["workloads"]) == ("not reachable", None)
    assert "not known" in door["note"]

    # Nor does an answer without a list say that it has none.
    _report(client, token, BERTH)
    assert _door(client)["workloads"] is None


def test_a_report_without_workloads(client):
    token = _agent(client, "ai-01", [BERTH])
    _report(client, token, {**BERTH, "workloads": []})
    door = _door(client)
    assert door["status"] == "reachable" and door["workloads"] == [] and door["reported"]
    assert "reported that it has no workloads" in door["note"]


@pytest.mark.parametrize("workloads", [[CODING], []])
def test_a_stale_report_says_so_by_the_engines_pages_rule(client, workloads):
    token = _agent(client, "ai-01")
    _report(client, token, {**BERTH, "workloads": workloads})
    limit = _page(client)["stale_after_s"]
    _age(limit - 10, "seen", "answered")
    assert _door(client)["status"] == "reachable"
    _age(limit + 10, "seen", "answered")
    door = _door(client)
    assert door["status"] == _engine(_page(client), "ai-01", "berth")["status"] == "stale"
    assert door["workloads"] == workloads and limit + 10 <= door["age_s"] < limit + 70
    assert "may have changed since" in door["note"] and "current" not in door["note"]


def test_a_front_door_that_stopped_answering_keeps_its_last_list_and_its_age(client):
    token = _agent(client, "ai-01")
    _report(client, token, {**BERTH, "workloads": [CODING]})
    _age(3600, "answered")
    _report(client, token, {**BERTH, "reachable": False, "error": "refused"})
    door = _door(client)
    # The report is new; the list in it is an hour old.
    assert door["status"] == "not reachable" and door["workloads"] == [CODING]
    assert 3600 <= door["age_s"] < 3660 and "last answer" in door["note"]


def test_a_refused_agents_workloads_count_for_nothing(client):
    token = _agent(client, "ai-01")
    _report(client, token, {**BERTH, "workloads": [CODING]})
    with new_session() as session:
        session.scalars(select(Agent)).one().refused = True
        session.commit()
    door = _door(client)
    assert door["status"] == "needs upgrade" and door["workloads"] == [CODING]
    assert "counts for nothing" in door["note"]


def test_a_front_door_named_like_an_earlier_engine_has_not_reported(client):
    """What answered before was another engine, so its answer says nothing of workloads."""
    token = _agent(client, "ai-01")
    _report(client, token, {**LLAMA, "name": "berth"})
    _report(client, token, {**BERTH, "reachable": False, "error": "refused"})
    assert _door(client)["workloads"] is None


def test_an_engine_listed_as_a_front_door_since_its_last_report_has_not_reported(client):
    """Its agent's hello comes before the first report by the new type."""
    token = _agent(client, "ai-01")
    _report(client, token, {**LLAMA, "name": "berth"})
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": PROTOCOL, "engines": [BERTH]})
    assert r.status_code == 200, r.text
    door = _door(client)
    assert (door["workloads"], door["reported"], door["age_s"]) == (None, None, None)
    assert "not known" in door["note"]
    _report(client, token, {**BERTH, "workloads": [CODING]})
    assert _door(client)["workloads"] == [CODING]


def test_the_local_agents_front_door_and_two_at_once(tmp_path):
    s = Settings(database_url=database_url(tmp_path),
                 engines=[EngineConfig(name="berth", type="berth", url="http://127.0.0.1:8769",
                                       key_env="BERTH_TEST_TOKEN")])
    s.llm.enabled = False
    client = TestClient(create_app(s))
    assert _door(client)["workloads"] is None
    with new_session() as session:
        engines.record(session, None, "local", [engines.EngineReport.from_dict(
            {**BERTH, "workloads": [CODING]})], 15)
    token = _agent(client, "ai-01")
    _report(client, token, {**BERTH, "workloads": [WRITING]})
    assert [(d["host"], d["workloads"]) for d in _workloads(client)["front_doors"]] == [
        ("local", [CODING]), ("ai-01", [WRITING])]


# ------------------------------------------------------------------ transfer statistics
def test_the_statistics_are_the_apis(client):
    _job(finished=utcnow(), seconds=10)
    _job(op="download", source=None, tier="flash", finished=utcnow(), size=0)
    _job(op="copy", source="ssd", tier="flash", state=JobState.failed, finished=utcnow())
    _job(op="trim", source=None, tier="ssd", finished=T0 - dt.timedelta(days=400))
    for args, params in (({}, {}), ({"days": 0}, {"days": 0}), ({"days": 7}, {"days": 7})):
        api = client.get("/api/jobs/stats", params=params).json()
        mine = _stats(client, **args)
        assert [{k: v for k, v in g.items() if k != "notes"} for g in mine["groups"]] \
            == api["groups"]
        assert mine["days"] == api["days"] and set(mine) == set(api)
    assert [g["op"] for g in _stats(client, days=0)["groups"]] == [
        "download", "copy", "copy", "trim"]
    assert len(_stats(client)["groups"]) == 3      # 30 days, as the API and the page


def test_a_figure_that_is_not_known_or_a_minimum_is_said_in_words(client):
    _job()
    _job(op="import", source=None, tier="flash", size=0, attempts=2)
    _job(op="import", source=None, tier="archive")
    _job(op="import", source=None, tier="archive", size=0)
    _job(op="import", source=None, tier="archive", state=JobState.failed)
    _job(op="remove", source=None, tier="ssd")
    groups = {(g["op"], g["tier"]): g for g in _stats(client, days=0)["groups"]}
    assert groups["copy", "ssd"]["notes"] == []

    unknown = groups["import", "flash"]
    figures = ("failed", "bytes", "median_seconds", "median_bytes_per_s")
    assert all(unknown[k] is None for k in figures)
    assert [n.split(" is not known")[0] for n in unknown["notes"]] == list(figures)

    least = groups["import", "archive"]
    assert (least["failed"], least["failed_at_least"]) == (1, True)
    assert (least["bytes"], least["bytes_at_least"]) == (100 * MB, True)
    assert [n.split(",")[0].split(":")[0] for n in least["notes"]] == [
        "At least 1 failed", f"At least {100 * MB} bytes"]

    assert groups["remove", "ssd"]["notes"] == [
        "median_bytes_per_s is not known: removing files moves no data, so it has no speed."]


def test_no_jobs_and_a_period_the_api_refuses(client):
    assert _stats(client)["groups"] == []
    # Refused, not turned into another period: 0 would mean every stored job.
    with pytest.raises(ToolError, match="422"):
        asyncio.run(build(client).call_tool("get_transfer_stats", {"days": -1}))


# ------------------------------------------------------------------ what the tools never do
def test_the_two_tools_only_read_and_show_nothing_private(client, monkeypatch):
    """No row changes, no program starts, nothing is asked of an engine, the source or any
    other host, and no address, token or job text comes back."""
    marker = "PLANTED-MARK-247"   # 16 characters: what the shortest column it goes in holds
    entry = {**BERTH, "url": f"http://{marker}.example.lan:8769",
             "ui_url": f"http://{marker}.example.lan/ui",
             "client_url": f"http://{marker}.example.lan:8080", "restrictions": marker}
    token = _agent(client, "ai-01", [entry])
    _report(client, token, {**entry, "error": marker, "workloads": [
        {**CODING, "api_key": marker, "prompt": marker}]})
    _job(op="remove", source=None, reason=marker, detail=marker, rule=marker, staging=marker,
         claim_id=marker)
    assert marker.lower() in client.get("/api/engines").text.lower()
    assert marker in client.get("/api/jobs").text       # there to be found
    with new_session() as session:
        sha = session.scalars(select(Agent)).one().token_sha256

    def rows() -> dict:
        with new_session() as session:
            return {t.name: session.execute(select(t)).all() for t in Base.metadata.sorted_tables}

    def never(*args, **kwargs):
        raise AssertionError("a read tool reached out of the service")

    before = rows()
    seen: list[httpx.Request] = []
    client.event_hooks = {"request": [seen.append], "response": []}
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", never)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", never)
    monkeypatch.setattr(socket, "create_connection", never)
    monkeypatch.setattr(subprocess.Popen, "__init__", never)
    server = build(client)
    said = json.dumps([_call(server, "list_workloads"),
                       _call(server, "get_transfer_stats", days=0)])
    monkeypatch.undo()

    assert "coding-default" in said and '"remove"' in said
    for private in (marker, marker.lower(), marker[:16], token, sha, "127.0.0.1", "http"):
        assert private not in said
    assert [(r.method, r.url.path) for r in seen] == [
        ("GET", "/api/engines"), ("GET", "/api/jobs/stats")]
    assert rows() == before
