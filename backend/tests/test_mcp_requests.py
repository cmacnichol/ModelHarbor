"""MCP tools of issues 395 to 398: ask for automatic placement, withdraw a waiting request,
read agent and tier warnings, and read the Evaluate proposal and the automation modes."""

from __future__ import annotations

import asyncio

import pytest
from alembic import command
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import MetaData, create_engine, select, text
from test_automation import _add, _call, _copies, _set, env  # noqa: F401
from test_mcp_tools import _requested, hub  # noqa: F401
from test_schema import _value

from modelharbor import schema
from modelharbor.agent.spec import PROTOCOL
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Dependency,
    DependencyKind,
    MoveRequest,
    Setting,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session
from modelharbor.mcp_server import build


def _tool(client, name: str, **args):
    return _call(build(client), name, **args)


def _refused(client, name: str, match: str, **args) -> None:
    with pytest.raises(ToolError, match=match):
        asyncio.run(build(client).call_tool(name, args))


def _assign(client, art_id: int, tier: str | None) -> None:
    with new_session() as session:
        tier_id = session.scalar(select(Tier.id).where(Tier.name == tier)) if tier else None
    r = client.patch(f"/api/catalog/artifacts/{art_id}", json={"assigned_tier_id": tier_id})
    assert r.status_code == 200, r.text


def _assigned(alias: str) -> str | None:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.alias == alias)).one()
        return art.assigned_tier.name if art.assigned_tier else None


def _state(request_id: int) -> str:
    with new_session() as session:
        return session.get(MoveRequest, request_id).state


# ------------------------------------------------------------------ 395: automatic placement
def test_automatic_placement_waits_for_the_user_and_is_applied_on_approval(env):  # noqa: F811
    client, _, _ = env
    _assign(client, _add("m", on=("flash",)), "flash")
    out = _tool(client, "request_automatic", model="m", reason="no need to keep it")
    assert (out["state"], out["phase"], out["source"], out["note"]) == (
        "pending", "pending", "mcp", "no need to keep it")
    assert out["tier"] is None and out["automatic"] is True and out["remove_hotter"] is False
    assert _assigned("m") == "flash"   # a model cannot apply it
    # It is listed with the move requests, where the user approves it.
    [listed] = client.get("/api/moves").json()
    assert (listed["id"], listed["state"], listed["automatic"]) == (out["id"], "pending", True)

    r = client.post(f"/api/moves/{out['id']}/approve")
    assert r.status_code == 200, r.text
    assert (r.json()["state"], r.json()["detail"]) == ("done", "set to automatic placement")
    assert _assigned("m") is None


def test_automatic_placement_follows_the_mode_for_mcp(env):  # noqa: F811
    client, _, _ = env
    _assign(client, _add("m", on=("flash",)), "flash")
    _set(client, requests={"mcp": "off"})
    _refused(client, "request_automatic", "403.*turned off", model="m")
    _set(client, requests={"mcp": "auto"})
    assert _tool(client, "request_automatic", model="m")["state"] == "done"
    assert _assigned("m") is None


def test_automatic_placement_leaves_an_approved_move_in_place(env):  # noqa: F811
    client, _, _ = env
    art_id = _add("m", on=("flash",))
    move = client.post("/api/moves", json={"artifact": "m", "tier": "ssd", "source": "ui"}).json()
    assert move["state"] == "approved"
    with new_session() as session:   # assigned without a Library click that would cancel it
        session.get(Artifact, art_id).assigned_tier = session.scalars(
            select(Tier).where(Tier.name == "ssd")).one()
        session.commit()
    _set(client, requests={"mcp": "auto"})
    assert _tool(client, "request_automatic", model="m")["state"] == "done"
    assert _state(move["id"]) == "approved"


def test_automatic_placement_is_refused_as_an_assignment_is(env):  # noqa: F811
    client, _, _ = env
    _add("plain")
    _refused(client, "request_automatic", "409.*already on automatic", model="plain")
    _refused(client, "request_automatic", "404.*no artifact", model="nope")

    user, draft, old, gone = (_add(n) for n in ("user", "draft", "old", "gone"))
    for art_id in (user, draft, old, gone):
        _assign(client, art_id, "flash")
    with new_session() as session:
        session.add(Dependency(artifact_id=user, requires_id=draft, kind=DependencyKind.draft))
        session.get(Artifact, old).superseded_by_id = user
        session.get(Artifact, gone).removed_at = utcnow()
        session.commit()
    _refused(client, "request_automatic", "409.*dependency", model="draft")
    _refused(client, "request_automatic", "409.*superseded", model=str(old))
    _refused(client, "request_automatic", "409.*removed", model=str(gone))
    assert client.get("/api/moves").json() == []


def test_approving_checks_again_that_the_model_may_be_changed(env):  # noqa: F811
    client, _, _ = env
    art_id, user = _add("m"), _add("user")
    _assign(client, art_id, "flash")
    _assign(client, user, "flash")   # a dependency takes its user's assignment
    out = _tool(client, "request_automatic", model="m")
    with new_session() as session:
        session.add(Dependency(artifact_id=user, requires_id=art_id, kind=DependencyKind.draft))
        session.commit()
    r = client.post(f"/api/moves/{out['id']}/approve")
    assert r.status_code == 409 and "dependency" in r.json()["detail"]
    assert _assigned("m") == "flash"


@pytest.mark.parametrize("body", [{}, {"tier": "flash", "automatic": True}])
def test_a_move_names_a_tier_or_automatic(env, body):  # noqa: F811
    client, _, _ = env
    _add("m")
    r = client.post("/api/moves", json={"artifact": "m"} | body)
    assert r.status_code == 422, r.text


# ------------------------------------------------------------------ 396: withdraw
def test_a_waiting_move_of_mcp_can_be_withdrawn_once(env):  # noqa: F811
    client, _, _ = env
    _add("m")
    req = _tool(client, "request_move", model="m", tier="ssd")
    out = _tool(client, "withdraw_move", request=req["id"])
    assert (out["state"], out["detail"]) == (
        "cancelled", "withdrawn by the MCP client that asked for it")
    _refused(client, "withdraw_move", "409.*cancelled request", request=req["id"])
    _refused(client, "withdraw_move", "404", request=999)


def test_an_automatic_placement_request_can_be_withdrawn(env):  # noqa: F811
    client, _, _ = env
    _assign(client, _add("m"), "flash")
    req = _tool(client, "request_automatic", model="m")
    assert _tool(client, "withdraw_move", request=req["id"])["state"] == "cancelled"
    assert _assigned("m") == "flash"


def test_only_a_waiting_move_of_mcp_is_withdrawn(env):  # noqa: F811
    client, _, _ = env
    _add("m")
    _set(client, requests={"api": "propose", "ui": "propose"})
    for source in ("api", "ui"):
        r = client.post("/api/moves", json={"artifact": "m", "tier": "ssd", "source": source})
        _refused(client, "withdraw_move", "403.*not made over MCP", request=r.json()["id"])
        assert _state(r.json()["id"]) == "pending"
    req = _tool(client, "request_move", model="m", tier="ssd")
    assert client.post(f"/api/moves/{req['id']}/approve").status_code == 200
    _refused(client, "withdraw_move", "409.*approved request", request=req["id"])
    assert _state(req["id"]) == "approved"


def test_a_proposed_download_of_mcp_is_withdrawn_as_a_dismissal(env, hub):  # noqa: F811
    client, _, _ = env
    asked = _requested(client)
    out = _tool(client, "withdraw_download", job=asked["job"])
    assert out == {"job": asked["job"], "alias": "m-gguf-q4", "tier": asked["tier"],
                   "state": "cancelled"}
    with new_session() as session:   # as a dismissal: the entry it wrote goes, the job too
        assert session.scalars(select(TransferJob)).first() is None
        assert session.scalars(select(Artifact)).first() is None
    _refused(client, "withdraw_download", "404", job=asked["job"])


def test_withdrawing_keeps_an_entry_the_request_did_not_write(env, hub):  # noqa: F811
    client, _, _ = env
    first = _requested(client)
    assert client.post(f"/api/jobs/{first['job']}/cancel").status_code == 200
    with new_session() as session:   # an entry the registry already has
        art = Artifact(alias="m-gguf-q4", repo="org/m-GGUF", format="gguf",
                       quantization="Q4", revision="a" * 40)
        art.files.append(ArtifactFile(path="m-Q4.gguf", size=1, sha256="0" * 64))
        session.add(art)
        session.commit()
    asked = _requested(client)
    assert _tool(client, "withdraw_download", job=asked["job"])["state"] == "cancelled"
    with new_session() as session:
        job = session.get(TransferJob, asked["job"])
        assert job.detail == "withdrawn by the MCP client that asked for it"
        assert session.scalars(select(Artifact)).one().alias == "m-gguf-q4"
    _refused(client, "withdraw_download", "409.*cancelled job", job=asked["job"])


def test_only_a_proposed_download_of_mcp_is_withdrawn(env, hub):  # noqa: F811
    client, _, _ = env
    r = client.post("/api/downloads/requests",
                    json={"repo": "org/m-GGUF", "variant": "Q4", "source": "api",
                          "note": "Download asked for by an MCP client"})
    assert r.status_code == 201, r.text
    theirs = r.json()["job"]["id"]
    _refused(client, "withdraw_download", "403.*not a download asked for over MCP", job=theirs)
    assert client.post(f"/api/jobs/{theirs}/cancel").status_code == 200

    mine = _requested(client)
    assert client.post(f"/api/jobs/{mine['job']}/approve").status_code == 200
    _refused(client, "withdraw_download", "409.*queued job", job=mine["job"])
    with new_session() as session:
        assert session.get(TransferJob, mine["job"]).state.value == "queued"


def test_a_download_the_user_started_is_not_withdrawn(env, hub):  # noqa: F811
    client, _, _ = env
    r = client.post("/api/downloads", json={"repo": "org/m-GGUF", "variant": "Q4"})
    assert r.status_code in (200, 201), r.text
    _refused(client, "withdraw_download", "403", job=r.json()["job"]["id"])


def test_0004_reads_who_asked_for_a_waiting_download(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with schema.exclusive(engine, foreign_keys=False) as conn:
        command.upgrade(schema.config(conn), "0002")
    meta = MetaData()
    meta.reflect(engine)
    jobs = meta.tables["transfer_job"]
    rows = [("download-request", "Download asked for by an MCP client: why"),
            ("download-request", "Download asked for by an API client: an MCP client"),
            ("download", "Download asked for by an MCP client")]
    with engine.begin() as conn:
        for n, (rule, reason) in enumerate(rows, 1):
            values = {c.name: _value(c, 1) for c in jobs.columns
                      if not c.nullable and c.name != "id"}
            conn.execute(jobs.insert().values(
                values | {"id": n, "rule": rule, "reason": reason, "state": "proposed"}))
    schema.upgrade(engine)
    with engine.connect() as conn:
        assert conn.scalars(text(
            "SELECT requester FROM transfer_job ORDER BY id")).all() == ["mcp", "api", None]
    engine.dispose()


# ------------------------------------------------------------------ 397: warnings and agents
def _agent(client, name: str, tiers: dict | None) -> str:
    """Add an agent; with `tiers`, it says hello and reports them."""
    token = client.post("/api/agents", json={"name": name}).json()["token"]
    if tiers is not None:
        r = client.post("/api/agent/hello", headers={"Authorization": f"Bearer {token}"},
                        json={"protocol": PROTOCOL, "version": "9.9.9", "engines": [],
                              "tiers": tiers})
        assert r.status_code == 200, r.text
    return token


def _choose(client, tier: str, agent: str) -> None:
    ids = {t["name"]: t["id"] for t in client.get("/api/tiers").json()}
    aid = next(a["id"] for a in client.get("/api/agents").json()["agents"] if a["name"] == agent)
    r = client.patch(f"/api/tiers/{ids[tier]}", json={"agent_id": aid, "local_agent": False})
    assert r.status_code == 200, r.text


def _report(client, tier: str, **more) -> dict:
    with new_session() as session:
        row = session.scalars(select(Tier).where(Tier.name == tier)).one()
        marker, folder = row.marker_id, row.folder
    return {"root": "/nas", "folder": folder, "path": f"/nas/{folder}", "present": True,
            "marker": marker, "storage": "s1", "free": 50_000_000_000,
            "total": 100_000_000_000, "read": True, "write": True} | more


def _by_name(rows: list[dict]) -> dict[str, dict]:
    return {r["name"]: r for r in rows}


def test_list_tiers_and_list_agents_tell_healthy_from_failing(env):  # noqa: F811
    client, worker, _ = env
    worker.tick()
    _agent(client, "good", {"flash": _report(client, "flash")})
    _agent(client, "bad", {"archive": _report(client, "archive", write=False,
                                               write_why="Permission denied")})
    _agent(client, "new", None)
    _choose(client, "flash", "good")
    _choose(client, "archive", "bad")
    page = _by_name(client.get("/api/tiers").json())
    tiers = _by_name(_tool(client, "list_tiers"))

    ok = tiers["flash"]
    assert (ok["agent"], ok["local_agent"], ok["note"]) == ("good", False, None)
    assert [ok[k] for k in ("agent_warning", "access_error", "read_only_note",
                            "folder_waiting", "storage_warning", "space_warning")] == [None] * 6
    failing = tiers["archive"]
    assert failing["agent"] == "bad" and "Permission denied" in failing["access_error"]
    for name, t in tiers.items():   # each line is what the Tiers page gets
        for k in ("agent", "agent_warning", "access_error", "read_only_note",
                  "folder_warning", "folder_waiting", "storage_warning", "space_warning",
                  "water_warning"):
            assert t[k] == page[name][k], (name, k)

    agents = _by_name(_tool(client, "list_agents"))
    assert set(agents) == {"local agent", "good", "bad", "new"}
    good = agents["good"]
    assert (good["status"], good["connected"], good["version"], good["note"]) == (
        "active", True, "9.9.9", None)
    assert good["file_work_for"] == ["flash"]
    [t] = good["tiers"]
    assert (t["tier"], t["reached"], t["write"], t["error"]) == ("flash", True, True, None)
    [t] = agents["bad"]["tiers"]
    assert t["write"] is False and "Permission denied" in t["error"]
    new = agents["new"]
    assert (new["status"], new["connected"], new["version"], new["tiers"]) == (
        "never connected", False, None, [])
    assert "not known" in new["note"]
    assert "token" not in str(agents).lower() and "sha256" not in str(agents)


def test_what_nothing_checked_is_said_as_unknown(env):  # noqa: F811
    client, _, _ = env   # the worker has not passed: the local agent checked nothing
    local = _by_name(_tool(client, "list_agents"))["local agent"]
    assert local["connected"] is None and "not known" in local["note"]
    assert local["tiers"] and all(t["reached"] is None for t in local["tiers"])
    for t in _tool(client, "list_tiers"):
        assert "not checked yet" in t["note"], t


def test_a_tier_nobody_works_is_not_reported_healthy(env):  # noqa: F811
    client, _, _ = env
    ids = {t["name"]: t["id"] for t in client.get("/api/tiers").json()}
    assert client.patch(f"/api/tiers/{ids['flash']}",
                        json={"local_agent": False}).status_code == 200
    note = _by_name(_tool(client, "list_tiers"))["flash"]["note"]
    assert "No agent does this tier's file work" in note and "drive space" in note


# ------------------------------------------------------------------ 398: proposal and modes
def _stored() -> list:
    with new_session() as session:
        return [[(c.__table__.name, {k.name: getattr(c, k.name) for k in c.__table__.columns})
                 for c in session.scalars(select(model).order_by(*model.__table__.primary_key))]
                for model in (TransferJob, MoveRequest, Setting, Artifact, Tier)]


def test_evaluate_and_automation_change_nothing(env):  # noqa: F811
    client, worker, _ = env
    _set(client, archive="propose", idle="auto")
    _add("m", on=("flash",))
    worker.tick()
    before, copies = _stored(), _copies(client, "m")
    proposal = _tool(client, "evaluate_tiers")
    assert proposal == client.post("/api/tiers/evaluate", json={"kind": "manual"}).json()
    assert ("copy", "m", "archive") in [(a["op"], a["alias"], a["tier"])
                                        for a in proposal["actions"]]
    assert {"blocked", "warnings", "usage_after"} <= set(proposal)
    modes = _tool(client, "get_automation")
    assert modes == {"rules": {"demand": "propose", "idle": "auto", "pressure": "propose",
                               "archive": "propose", "update": "auto"},
                     "mcp_move_requests": "propose", "window": None, "in_window": True}
    assert _stored() == before and _copies(client, "m") == copies


def test_evaluate_needs_no_admin_token_and_says_why_it_cannot(env):  # noqa: F811
    client, _, _ = env
    for tier in client.get("/api/tiers").json():
        client.delete(f"/api/tiers/{tier['id']}")
    _refused(client, "evaluate_tiers", "400.*no (serving )?tier")
