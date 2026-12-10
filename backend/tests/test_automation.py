"""Automation rules, proposed jobs and move requests, through the HTTP API with the local
agent working on temp folders."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select

from modelharbor.agent.local import Worker, copy_dir
from modelharbor.app import create_app
from modelharbor.catalog.models import Artifact, ArtifactFile, Copy, CopyState, Tier, utcnow
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.tiers.automation import Automation

LONG_AGO = utcnow() - dt.timedelta(days=60)


@pytest.fixture
def env(tmp_path):
    """Three tiers in temp folders on this machine, local agent on. ssd holds 10 kB."""
    s = Settings(
        database_url=f"sqlite:///{(tmp_path / 't.db').as_posix()}",
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=0.00001)
               for i, (n, r) in enumerate(
                   (("ssd", "serving"), ("flash", "ready"), ("archive", "archive")), start=1)],
    )
    s.llm.enabled = False
    s.local_agent.enabled = True
    client = TestClient(create_app(s))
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


def test_the_last_copy_is_never_removed_by_a_rule(env):
    client, worker, _ = env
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


def test_protected_rule_copies_to_the_archive_tier(env):
    client, worker, _ = env
    _set(client, protected="auto")
    _add("mine", protected=True)
    worker.tick()
    assert _copies(client, "mine") == {"flash": "verified", "archive": "verified"}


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
    s = Settings(database_url=f"sqlite:///{(tmp_path / 't.db').as_posix()}",
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="other",
                                   root=str(tmp_path / "ssd")),
                        TierConfig(name="flash", level=2, host="local",
                                   root=str(tmp_path / "flash"))])
    s.llm.enabled = False
    s.local_agent.enabled = True
    client, worker = TestClient(create_app(s)), Worker(s)
    _add("m")
    move = _move(client, "m", "ssd").json()["id"]
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "request", "queued")]   # no agent there
    client.post(f"/api/moves/{move}/cancel")
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "request", "cancelled")]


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
    assert names == ["list_models", "list_moves", "list_tiers", "report_usage", "request_move"]

    assert [t["name"] for t in _call(server, "list_tiers")] == ["ssd", "flash", "archive"]
    models = _call(server, "list_models", query="M")
    assert models[0]["alias"] == "m" and models[0]["copies"] == {"flash": "verified"}

    req = _call(server, "request_move", model="m", tier="ssd", reason="faster answers")
    assert (req["state"], req["source"], req["note"]) == ("pending", "mcp", "faster answers")
    worker.tick()
    assert _copies(client, "m") == {"flash": "verified"}   # a model cannot approve it
    assert _call(server, "list_moves")["requests"][0]["state"] == "pending"

    with pytest.raises(ToolError, match="404.*no artifact"):
        asyncio.run(server.call_tool("request_move", {"model": "nope", "tier": "ssd"}))
    assert "recorded" in str(_call(server, "report_usage", model="m"))
