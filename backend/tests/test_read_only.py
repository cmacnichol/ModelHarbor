"""Read-only per tier and agent, set in the tier's settings on the Tiers page (issue 32;
docs/host-agent.md, "Each tier chooses its agent"). The setting only narrows: a read-only
pair is given scans and copies out of the tier, never a job that writes there, whatever the
agent's agent.yml says, and clearing it never makes a writer of an agent that is not one."""

from __future__ import annotations

from pathlib import Path

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_host_agent import (
    _add_agent,
    _artifact,
    _assign,
    _auth,
    _copies,
    _deny,
    _host,
    _jobs,
    _markers,
    _reported,
    _tier_id,
    _tiers,
)

from modelharbor.agent.client import ServiceClient
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    ArtifactFile,
    JobState,
    StagingCleanup,
    Tier,
    TierReadOnly,
    TransferJob,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers import dispatch
from modelharbor.tiers.state import no_copy_routes

SET = "set on the Tiers page"
ADMIN = "b" * 32


@pytest.fixture
def world(tmp_path):
    """The service and two tier folders as a host sees them, as in test_host_agent."""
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


def _set(client, tier, *, agents=None, local=None, headers=None):
    body: dict = {}
    if agents is not None:
        body["read_only_agents"] = agents
    if local is not None:
        body["local_read_only"] = local
    return client.patch(f"/api/tiers/{_tier_id(client, tier)}", json=body,
                        headers=headers or {})


def _route(settings, op: str, tier: str, source: str | None = None) -> str:
    """Who runs a job of `op` on `tier` now: an agent's name, "local", or the wait reason.
    The job is made in a session that is rolled back, so nothing is kept."""
    with new_session() as session:
        tiers = {t.name: t for t in session.scalars(select(Tier))}
        art = Artifact(alias="probe", repo="org/probe", format="mlx", revision="a" * 40)
        art.files.append(ArtifactFile(path="w", size=1, sha256="0" * 64))
        job = TransferJob(op=op, artifact=art, tier=tiers[tier],
                          source_tier=tiers[source] if source else None,
                          state=JobState.proposed, rule="user", reason="r")
        session.add(job)
        session.flush()
        if op == "scan":
            who, why = dispatch.tier_runner(tiers[tier], dispatch.READ, "scan", settings)
        else:
            who, why = dispatch.runner(job, settings)
        name = None
        if who is not None:
            name = "local" if who.local else session.get(Agent, who.agent_id).name
        session.rollback()
    return name or why or ""


def _ready_host(client, roots, **kw):
    """ai-01 chooses both tiers, reaches them and has said hello."""
    agent_id, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots, **kw)
    agent.hello()
    return agent_id, token, agent


def _local_tiers(client, tmp_path) -> dict[str, Path]:
    """Tick Local agent on both tiers, with their roots on this machine in `local_roots`.
    Returns the model folders (root joined with the folder `models`)."""
    roots = {"ssd": tmp_path / "svc" / "ssd" / "models",
             "flash": tmp_path / "svc" / "flash" / "models"}
    for name, root in roots.items():
        root.mkdir(parents=True)
        client.app.state.settings.local_roots[name] = str(root.parent)
        r = client.patch(f"/api/tiers/{_tier_id(client, name)}", json={"local_agent": True})
        assert r.status_code == 200, r.text
    return roots


# ------------------------------------------------------------------ routing: a host agent
def test_a_host_agent_set_read_only_gets_scans_and_copies_out_only(world):
    client, settings, roots = world
    agent_id, _, _ = _ready_host(client, roots)
    for op in ("download", "remove", "import", "scan"):
        assert _route(settings, op, "flash") == "ai-01", op
    assert _route(settings, "copy", "flash", "ssd") == "ai-01"

    assert _set(client, "flash", agents=[agent_id]).status_code == 200
    waits = f"waiting for agent ai-01, which has flash read-only ({SET})"
    for op in ("download", "remove", "import"):
        assert _route(settings, op, "flash") == waits, op
    assert _route(settings, "copy", "flash", "ssd") == (
        f"waiting: no agent reads ssd and writes flash: ai-01 has flash read-only ({SET})")
    assert _route(settings, "copy", "ssd", "flash") == "ai-01"   # the tier as the source
    assert _route(settings, "scan", "flash") == "ai-01"
    for op in ("download", "remove", "import"):   # the other tier is untouched
        assert _route(settings, op, "ssd") == "ai-01", op

    flash = _tiers(client)["flash"]
    assert (flash["has_agent"], flash["can_scan"]) == (False, True)


def test_the_copy_route_through_the_source_tiers_agent_needs_it_to_write_the_destination(
        world):
    client, settings, roots = world
    ai_id, ai = _add_agent(client, tiers=("ssd",))        # maps ssd and flash
    _, ws = _add_agent(client, name="workstation", tiers=("flash",))
    _markers(client, ai, roots)
    _host(client, ai, roots).hello()
    _host(client, ws, {"flash": roots["flash"]}, name="workstation").hello()
    assert _route(settings, "copy", "flash", "ssd") == "ai-01"   # the source tier's agent

    _set(client, "flash", agents=[ai_id])
    assert _route(settings, "copy", "flash", "ssd") == (
        "waiting: no agent reads ssd and writes flash: workstation does not have ssd in its "
        f"agent.yml; ai-01 has flash read-only ({SET}); map the serving tier ssd on "
        "workstation's agent (`read_only: true` is enough)")
    assert _route(settings, "download", "flash") == "workstation"   # its own writer


# ------------------------------------------------------------------ routing: the local agent
def test_the_local_agent_set_read_only_gets_scans_and_copies_out_only(world, tmp_path):
    client, settings, _ = world
    _local_tiers(client, tmp_path)
    for op in ("download", "remove", "import", "scan"):
        assert _route(settings, op, "flash") == "local", op

    assert _set(client, "flash", local=True).status_code == 200
    assert _route(settings, "download", "flash") == (
        f"waiting: the local agent has flash read-only ({SET})")
    assert _route(settings, "remove", "flash") == (
        f"waiting: the local agent has flash read-only ({SET})")
    assert _route(settings, "import", "flash") == (
        f"waiting: the local agent has flash read-only ({SET})")
    assert _route(settings, "copy", "flash", "ssd") == (
        "waiting: no agent reads ssd and writes flash: the local agent has flash read-only "
        f"({SET})")
    assert _route(settings, "copy", "ssd", "flash") == "local"
    assert _route(settings, "scan", "flash") == "local"
    assert _route(settings, "download", "ssd") == "local"

    flash = _tiers(client)["flash"]
    assert (flash["has_agent"], flash["can_scan"], flash["access_error"]) == (False, True, None)
    assert flash["read_only_note"] == (
        f"the local agent has flash read-only ({SET}): no agent writes flash, so downloads, "
        "imports, removals and copies to it wait")


def test_the_local_agent_never_writes_the_marker_of_a_tier_it_has_read_only(world, tmp_path):
    from modelharbor.agent.local import LocalAgent

    client, settings, _ = world
    local = _local_tiers(client, tmp_path)
    _set(client, "ssd", local=True)
    art = _artifact({"ssd": local["ssd"]}, on="ssd")
    _assign(client, art, "flash")   # a copy out of ssd, which has no marker yet
    agent = LocalAgent(settings=settings)
    with new_session() as session:
        job, spec = agent.next_job(session)
        agent.run_claimed(session, job, spec)
    assert not (local["ssd"] / ".modelharbor-tier").exists()
    job = client.get("/api/jobs").json()["jobs"][0]
    assert job["state"] == "queued" and "read-only" in job["detail"]
    assert "flash" not in _copies(client)

    r = client.post(f"/api/tiers/{_tier_id(client, 'ssd')}/marker")
    assert r.status_code == 409 and "read-only" in r.json()["detail"]
    assert not (local["ssd"] / ".modelharbor-tier").exists()


# ------------------------------------------------------------------ the narrower of the two
def test_the_narrower_of_agent_yml_and_the_setting_wins(world):
    client, settings, roots = world
    agent_id, _, agent = _ready_host(client, roots, read_only=("flash",))
    waits = "waiting for agent ai-01, which has flash read-only"
    assert _route(settings, "download", "flash") == waits   # agent.yml alone

    _set(client, "flash", agents=[agent_id])                 # both
    assert _route(settings, "download", "flash") == waits
    _set(client, "flash", agents=[])                         # cleared: agent.yml still holds
    assert _route(settings, "download", "flash") == waits

    agent.cfg.tiers["flash"].read_only = False               # agent.yml writable again
    agent.hello()
    assert _route(settings, "download", "flash") == "ai-01"
    _set(client, "flash", agents=[agent_id])                 # the setting alone
    assert _route(settings, "download", "flash") == f"{waits} ({SET})"


def test_clearing_the_setting_never_makes_a_writer(world):
    client, settings, roots = world
    ai_id, ai = _add_agent(client, tiers=("flash",))
    _markers(client, ai, roots)
    _host(client, ai, {"ssd": roots["ssd"]}).hello()        # does not have flash
    for agents in ([ai_id], []):
        assert _set(client, "flash", agents=agents).status_code == 200
        assert _route(settings, "download", "flash") == (
            "waiting for agent ai-01, which does not have flash in its agent.yml")
        assert _tiers(client)["flash"]["has_agent"] is False


# ------------------------------------------------------------------ checks and pages
def test_a_failed_write_check_is_not_an_error_for_a_pair_set_read_only(world, monkeypatch):
    client, _, roots = world
    agent_id, token = _add_agent(client)
    _markers(client, token, roots)
    _deny(monkeypatch, "write_probe", [roots["flash"]])
    _host(client, token, roots).hello()
    assert _reported(client)["flash"]["error"] == "Write failed: Permission denied"
    assert _tiers(client)["flash"]["access_error"] == "Write failed: Permission denied"

    _set(client, "flash", agents=[agent_id])
    t = _reported(client)["flash"]
    assert (t["error"], t["read_only_set"]) == (None, True)
    flash = _tiers(client)["flash"]
    assert flash["access_error"] is None and flash["has_agent"] is False
    assert flash["read_only_note"] == (
        f"ai-01 has flash read-only ({SET}): no agent writes flash, so downloads, imports, "
        "removals and copies to it wait")


def test_the_tiers_agent_list_shows_one_row_per_agent_that_has_the_tier(world, tmp_path):
    client, _, roots = world
    ai_id, ai = _add_agent(client, tiers=("flash",))
    ws_id, ws = _add_agent(client, name="workstation", tiers=())
    _add_agent(client, name="elsewhere", tiers=())              # has neither tier
    _markers(client, ai, roots)
    _host(client, ai, roots).hello()
    _host(client, ws, {"flash": roots["flash"]}, name="workstation",
          read_only=("flash",)).hello()
    client.patch(f"/api/tiers/{_tier_id(client, 'flash')}", json={"local_agent": True})
    _set(client, "flash", agents=[ai_id])

    rows = _tiers(client)["flash"]["agents"]
    assert [(r["name"], r["part"], r["read_only"], r["access"], r["error"]) for r in rows] == [
        ("ai-01", "file work", True, f"read-only ({SET})", False),
        ("local agent", "fallback", False, "not checked yet", False),
        ("workstation", "mapped", False, "read-only (agent.yml)", False),
    ]
    assert rows[0]["agent_id"] == ai_id and rows[1]["agent_id"] is None
    assert rows[2]["agent_id"] == ws_id
    ssd = [r["name"] for r in _tiers(client)["ssd"]["agents"]]
    assert ssd == ["ai-01"]   # maps ssd, though ssd chose nobody


def test_the_chosen_agents_yml_read_only_is_a_note_not_an_error(world):
    client, _, roots = world
    _ready_host(client, roots, read_only=("flash",))
    flash = _tiers(client)["flash"]
    assert flash["access_error"] is None and flash["has_agent"] is False
    assert flash["read_only_note"].startswith("ai-01 has flash read-only (agent.yml)")


def test_staging_on_a_tier_set_read_only_is_not_handed_to_that_agent(world):
    client, _, roots = world
    agent_id, token = _add_agent(client)
    _markers(client, token, roots)
    with new_session() as session:
        flash = session.scalars(select(Tier).where(Tier.name == "flash")).one()
        session.add(StagingCleanup(tier_id=flash.id, folder=".modelharbor-staging/job1-a"))
        session.commit()
    _set(client, "flash", agents=[agent_id])
    out = _host(client, token, roots).hello()
    assert out["cleanup"] == []
    _set(client, "flash", agents=[])
    assert [c["tier"] for c in _host(client, token, roots).hello()["cleanup"]] == ["flash"]


def test_init_tier_refuses_a_tier_that_is_read_only_for_the_agent(world, capsys):
    from modelharbor.agent.cli import cmd_init_tier

    client, _, roots = world
    agent_id, token = _add_agent(client)
    agent = _host(client, token, roots)
    _set(client, "flash", agents=[agent_id])
    service = ServiceClient("http://testserver", token, http=client)
    assert cmd_init_tier(agent.cfg, None, "flash", True, client=service) == 1
    assert "read-only" in capsys.readouterr().out
    assert not (roots["flash"] / ".modelharbor-tier").exists()
    assert cmd_init_tier(agent.cfg, None, "ssd", True, client=service) == 0
    agent.cfg.tiers["ssd"].read_only = True   # agent.yml read-only: refused too
    (roots["ssd"] / ".modelharbor-tier").unlink()
    assert cmd_init_tier(agent.cfg, None, "ssd", True, client=service) == 1


# ------------------------------------------------------------------ the API
def test_setting_and_clearing_read_only(world):
    client, _, roots = world
    agent_id, _ = _add_agent(client)
    r = _set(client, "flash", agents=[agent_id], local=True)
    assert r.status_code == 200
    assert r.json()["local_read_only"] is True and r.json()["read_only_agents"] == [agent_id]
    r = _set(client, "flash", agents=[agent_id])     # sent again: kept once
    assert r.json()["read_only_agents"] == [agent_id]
    r = client.patch(f"/api/tiers/{_tier_id(client, 'flash')}", json={"name": "fast"})
    assert r.json()["read_only_agents"] == [agent_id]   # other changes leave it
    r = client.patch(f"/api/tiers/{_tier_id(client, 'fast')}",
                     json={"read_only_agents": [], "local_read_only": False})
    assert r.json()["read_only_agents"] == [] and r.json()["local_read_only"] is False
    with new_session() as session:
        assert session.scalars(select(TierReadOnly)).all() == []

    r = client.patch(f"/api/tiers/{_tier_id(client, 'fast')}", json={"read_only_agents": [999]})
    assert r.status_code == 422 and "no agent 999" in r.json()["detail"]


def test_read_only_needs_the_admin_token_when_one_is_set(world, monkeypatch):
    client, _, _ = world
    agent_id, _ = _add_agent(client, tiers=())
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", ADMIN)
    assert _set(client, "flash", agents=[agent_id]).status_code == 401
    assert _set(client, "flash", local=True).status_code == 401
    wrong = {"X-Admin-Token": "c" * 32}
    assert _set(client, "flash", agents=[agent_id], headers=wrong).status_code == 401
    assert _tiers(client)["flash"]["read_only_agents"] == []
    assert _tiers(client)["flash"]["local_read_only"] is False
    r = _set(client, "flash", agents=[agent_id], local=True, headers={"X-Admin-Token": ADMIN})
    assert r.status_code == 200 and r.json()["read_only_agents"] == [agent_id]
    r = _set(client, "flash", agents=[], headers=_auth(ADMIN))
    assert r.status_code == 200 and r.json()["read_only_agents"] == []


# ------------------------------------------------------------------ copy routes (issue 33)
def _routes() -> dict[tuple[str, str], str]:
    with new_session() as session:
        return no_copy_routes(session)


def test_a_pair_set_read_only_so_nobody_copies_colder_proposes_a_download(world):
    """The planned layout: the inference host's agent maps the flash share too, but the user
    keeps the NAS to one writer by setting it read-only there. No agent then copies ssd to
    flash, and the download in place of the copy is proposed, never queued."""
    client, settings, roots = world
    ai_id, ai = _add_agent(client, tiers=("ssd",))
    _, ws = _add_agent(client, name="workstation", tiers=("flash",))
    _markers(client, ai, roots)
    _host(client, ai, roots).hello()
    workstation = _host(client, ws, {"flash": roots["flash"]}, name="workstation")
    workstation.hello()
    assert ("ssd", "flash") not in _routes()

    _set(client, "flash", agents=[ai_id])
    reason = _routes()[("ssd", "flash")]
    assert reason == ("no agent reads ssd and writes flash: workstation does not have ssd in "
                      f"its agent.yml; ai-01 has flash read-only ({SET}); map the serving "
                      "tier ssd on workstation's agent (`read_only: true` is enough)")
    # The routing says the same, from the same access function.
    assert _route(settings, "copy", "flash", "ssd") == f"waiting: {reason}"

    _assign(client, _artifact(roots, on="ssd"), "flash")
    job = client.get("/api/jobs").json()["jobs"][0]
    assert (job["op"], job["tier"], job["state"], job["rule"]) == (
        "download", "flash", "proposed", "redownload")
    assert job["reason"].endswith(reason)
    assert workstation.once() is False and _copies(client) == {"ssd": "verified"}

    _set(client, "flash", agents=[])   # cleared: the copy is made after all
    from modelharbor.tiers import jobs as jobq
    with new_session() as session:
        jobq.reconcile(session)
    assert [(op, tier, state) for op, tier, state, _ in _jobs(client)] == [
        ("download", "flash", "cancelled"), ("copy", "flash", "queued")]


def test_the_local_agent_set_read_only_counts_in_the_copy_routes(world, tmp_path):
    client, _, roots = world
    _local_tiers(client, tmp_path)
    _, ws = _add_agent(client, name="workstation", tiers=("flash",))   # local as fallback
    _host(client, ws, {"flash": roots["flash"]}, name="workstation").hello()
    assert ("ssd", "flash") not in _routes()
    _set(client, "flash", local=True)
    assert _routes()[("ssd", "flash")] == (
        "no agent reads ssd and writes flash: workstation does not have ssd in its "
        f"agent.yml; the local agent has flash read-only ({SET}); map the serving tier ssd "
        "on workstation's agent (`read_only: true` is enough)")


def test_no_copy_route_where_nobody_could_write_the_destination(world):
    """A tier no configured agent writes cannot take a download either: no proposal."""
    client, _, roots = world
    agent_id, _, _ = _ready_host(client, roots)
    _set(client, "flash", agents=[agent_id])
    assert ("ssd", "flash") not in _routes()


@pytest.mark.parametrize("read_only", [(), ("flash",), ("ssd",)])
def test_the_routing_and_the_copy_routes_agree(world, read_only):
    """With every agent connected and its checks passed, a copy is routed exactly when the
    copy routes say some agent copies between the two tiers."""
    client, settings, roots = world
    ai_id, ai = _add_agent(client, tiers=("ssd",))
    ws_id, ws = _add_agent(client, name="workstation", tiers=("flash",))
    _markers(client, ai, roots)
    _host(client, ai, roots).hello()
    _host(client, ws, roots, name="workstation").hello()
    for tier in read_only:
        _set(client, tier, agents=[ai_id, ws_id])
    routes = _routes()
    for source, dest in (("ssd", "flash"), ("flash", "ssd")):
        routed = not _route(settings, "copy", dest, source).startswith("waiting")
        assert routed == ((source, dest) not in routes) or (
            # a destination nobody writes is left out of the routes: the copy waits
            not routed and not _tiers(client)[dest]["has_agent"]), (source, dest)


# ------------------------------------------------------------------ nothing written on disk
def _cleanup_row(tier: str, folder: str) -> None:
    with new_session() as session:
        row = session.scalars(select(Tier).where(Tier.name == tier)).one()
        session.add(StagingCleanup(tier_id=row.id, folder=folder))
        session.commit()


def _cleanups() -> list[str]:
    with new_session() as session:
        return [r.folder for r in session.scalars(select(StagingCleanup)
                                                  .order_by(StagingCleanup.id))]


def test_the_local_agent_keeps_staging_on_a_tier_it_has_read_only(world, tmp_path):
    """Review of PR 82: the worker's sweep deleted staging on a read-only tier."""
    from modelharbor.agent.local import Worker

    client, settings, _ = world
    local = _local_tiers(client, tmp_path)
    leftover = local["flash"] / ".modelharbor-staging" / "job7-ab"
    leftover.mkdir(parents=True)
    (leftover / "part").write_bytes(b"x")
    _cleanup_row("flash", ".modelharbor-staging/job7-ab")
    _set(client, "flash", local=True)
    worker = Worker(settings)
    worker.tick()
    worker.tick()
    assert (leftover / "part").read_bytes() == b"x"
    assert _cleanups() == [".modelharbor-staging/job7-ab"]

    _set(client, "flash", local=False)   # writing is allowed again
    worker.tick()
    assert not leftover.exists() and _cleanups() == []


def test_the_local_agent_writes_no_probe_on_a_tier_it_has_read_only(world, tmp_path,
                                                                      monkeypatch):
    from modelharbor.agent import runner
    from modelharbor.agent.local import LocalAgent

    client, settings, _ = world
    _local_tiers(client, tmp_path)
    agent = LocalAgent(settings=settings)
    with new_session() as session:
        agent.check_access(session)
    _set(client, "flash", local=True)   # a change of the setting is checked afresh
    probed: list[str] = []
    real = runner.write_probe
    monkeypatch.setattr(runner, "write_probe",
                        lambda root, probe: probed.append(Path(root).parent.name)
                        or real(root, probe))
    with new_session() as session:
        assert agent.check_access(session) == ["flash"]
    assert probed == []
    rows = {t["tier"]: t for t in client.get("/api/agents").json()["local"]["tiers"]}
    assert rows["flash"]["write"] is None and rows["flash"]["error"] is None
    assert rows["flash"]["read_only_set"] is True


def test_a_host_agent_learns_the_setting_and_writes_nothing_there(world, monkeypatch):
    """The service tells the agent which tiers it set read-only for it (the tier info at
    hello, and every ping answer): the agent writes no probe there, deletes no staging there
    and releases a job that would write there, should one ever reach it."""
    from modelharbor.agent import runner
    from modelharbor.agent.spec import JobSpec, Place

    client, _, roots = world
    agent_id, token = _add_agent(client)
    _markers(client, token, roots)
    _set(client, "flash", agents=[agent_id])
    probed: list[str] = []
    real = runner.write_probe
    monkeypatch.setattr(runner, "write_probe",
                        lambda root, probe: probed.append(Path(root).parent.name)
                        or real(root, probe))
    agent = _host(client, token, roots)
    agent.hello()
    assert probed == ["ssd"]
    assert agent.service_read_only == {"flash"}
    t = _reported(client)["flash"]
    assert (t["write"], t["read_only"], t["error"]) == (None, False, None)

    leftover = roots["flash"] / ".modelharbor-staging" / "job1-a"
    leftover.mkdir(parents=True)
    agent.do_cleanup([{"id": 1, "tier": "flash", "folder": ".modelharbor-staging/job1-a"}])
    assert leftover.exists() and agent.cleaned == []

    spec = JobSpec(job=1, claim="c", op="remove", dest=Place("flash", "hf/o/m"), files=[])
    monkeypatch.setattr(agent, "finish", lambda *a: None)
    result = agent.run_job(spec)
    assert result.status == "released" and "read-only" in result.reason

    _set(client, "flash", agents=[])     # cleared: the next ping answer says so
    agent.ping_once()
    assert agent.service_read_only == set()
