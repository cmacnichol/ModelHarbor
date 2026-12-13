"""A tier is one storage location (docs/host-agent.md, "Tier marker"): several agents may
map a tier only when it is the same share. A second marker is never written by itself, each
written marker holds a storage id, and the service flags a tier whose agents read different
ones. The upgrade keeps an old root as the local root only where the local agent used it."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from test_host_agent import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _artifact,
    _assign,
    _host,
    _markers,
    _reported,
    _tier_id,
    _tiers,
    world,
)

from modelharbor.agent import executor
from modelharbor.agent.cli import cmd_init_tier
from modelharbor.agent.client import ServiceClient
from modelharbor.agent.config import AgentConfig, TierPath
from modelharbor.agent.local import LocalAgent
from modelharbor.agent.spec import MARKER_FILE
from modelharbor.app import create_app
from modelharbor.catalog.models import Agent, Tier
from modelharbor.db import new_session
from modelharbor.tiers import upgrade


def _secrets(token):
    return type("S", (), {"token": token, "origin": "test", "warnings": []})()


def _other(tmp_path, name="other"):
    """A second host's own disk: a root with the tier's folder, and no marker."""
    model = tmp_path / name / "models"
    model.mkdir(parents=True)
    return model


def test_a_written_marker_holds_a_storage_id_and_an_older_one_has_none(tmp_path):
    executor.write_marker(tmp_path, "id-1", "ssd")
    first = executor.read_storage(tmp_path)
    assert executor.read_marker(tmp_path) == "id-1" and first
    executor.write_marker(tmp_path, "id-1", "ssd")
    assert executor.read_storage(tmp_path) != first          # a new id at each write
    (tmp_path / MARKER_FILE).write_text("id-1\nssd\n", encoding="utf-8")
    assert executor.read_marker(tmp_path) == "id-1"          # a marker from before
    assert executor.read_storage(tmp_path) is None
    assert executor.read_storage(tmp_path / "nowhere") is None


def test_init_tier_refuses_a_second_storage_for_a_tier(world, tmp_path, capsys):  # noqa: F811
    client, _, roots_ = world
    _, ai = _add_agent(client)
    _, ws = _add_agent(client, name="workstation", tiers=())
    _markers(client, ai, roots_)
    _host(client, ai, roots_).hello()                        # the marker is known as written
    other = _other(tmp_path)
    cfg = AgentConfig(service="http://testserver", name="workstation",
                      tiers={"ssd": TierPath(other.parent)})
    sc = ServiceClient("http://testserver", ws, http=client)
    assert cmd_init_tier(cfg, _secrets(ws), "ssd", True, client=sc) == 1
    out = capsys.readouterr().out
    assert "written before" in out and "one storage location" in out and "--replace" in out
    assert not (other / MARKER_FILE).exists()
    # The user says this folder is the tier's storage now.
    assert cmd_init_tier(cfg, _secrets(ws), "ssd", True, client=sc, replace=True) == 0
    assert executor.read_storage(other)


def test_init_tier_writes_where_a_copy_shows_it_is_the_tiers_storage(world, capsys):  # noqa: F811
    """The marker was written before and is gone, but a verified copy's folder is here: the
    same storage, so no --replace is needed."""
    client, _, roots_ = world
    _, ai = _add_agent(client)
    _markers(client, ai, roots_)
    _host(client, ai, roots_).hello()
    _artifact(roots_, on="flash")
    (roots_["flash"] / MARKER_FILE).unlink()
    cfg = AgentConfig(service="http://testserver", name="ai-01",
                      tiers={"flash": TierPath(roots_["flash"].parent)})
    sc = ServiceClient("http://testserver", ai, http=client)
    assert cmd_init_tier(cfg, _secrets(ai), "flash", True, client=sc) == 0
    assert (roots_["flash"] / MARKER_FILE).is_file()


def test_agents_on_different_storage_under_one_tier_name_are_flagged(world, tmp_path):  # noqa: F811
    client, _, roots_ = world
    _, ai = _add_agent(client)
    _, ws = _add_agent(client, name="workstation", tiers=())
    _markers(client, ai, roots_)
    _host(client, ai, roots_).hello()
    # The same share seen by a second agent: one marker, one storage id, no warning.
    same = _host(client, ws, {"ssd": roots_["ssd"]}, name="workstation")
    same.hello()
    assert _reported(client, "workstation")["ssd"]["reached"]
    assert _tiers(client)["ssd"]["storage_warning"] is None
    # Another disk given the same tier's marker (copied by hand, or --replace).
    other = _other(tmp_path)
    executor.write_marker(other, executor.read_marker(roots_["ssd"]) or "", "ssd")
    _host(client, ws, {"ssd": other}, name="workstation").hello()
    assert _reported(client, "workstation")["ssd"]["reached"]
    warning = _tiers(client)["ssd"]["storage_warning"]
    assert warning and "more than one storage location" in warning
    assert "ai-01" in warning and "workstation" in warning
    assert _tiers(client)["flash"]["storage_warning"] is None
    # A marker from before storage ids beside one with an id is a mismatch too.
    (other / MARKER_FILE).write_text(
        f"{executor.read_marker(roots_['ssd'])}\nssd\n", encoding="utf-8")
    _host(client, ws, {"ssd": other}, name="workstation").hello()
    assert "no storage id" in (_tiers(client)["ssd"]["storage_warning"] or "")


def test_markers_from_before_storage_ids_on_one_share_are_not_flagged(world):  # noqa: F811
    client, _, roots_ = world
    _, ai = _add_agent(client)
    _, ws = _add_agent(client, name="workstation", tiers=())
    _markers(client, ai, roots_)
    marker = roots_["ssd"] / MARKER_FILE
    marker.write_text(f"{executor.read_marker(roots_['ssd'])}\nssd\n", encoding="utf-8")
    _host(client, ai, roots_).hello()
    _host(client, ws, {"ssd": roots_["ssd"]}, name="workstation").hello()
    assert _reported(client, "workstation")["ssd"]["reached"]
    assert _tiers(client)["ssd"]["storage_warning"] is None


def test_the_local_agent_writes_no_second_marker_by_itself(world, tmp_path):  # noqa: F811
    """A host agent wrote the tier's marker on its own disk. The local agent, given another
    folder for the same tier, does not reach it and writes no marker there: once a tier's
    marker is written, a job carries its id and the folder must hold it."""
    client, settings, roots_ = world
    _, ai = _add_agent(client)
    _markers(client, ai, roots_)
    _host(client, ai, roots_).hello()
    model = _other(tmp_path, "svc-ssd")
    for name in ("ssd", "flash"):
        client.patch(f"/api/tiers/{_tier_id(client, name)}", json={"local_agent": True})
    settings.local_roots["ssd"] = str(model.parent)
    settings.local_roots["flash"] = str(roots_["flash"].parent)
    _assign(client, _artifact(roots_, on="flash"), "ssd")
    agent = LocalAgent(settings=settings)
    with new_session() as session:
        agent.check_access(session, force=True)
        while (claimed := agent.next_job(session)) is not None:
            agent.run_claimed(session, *claimed)
            break
    assert not (model / MARKER_FILE).exists()
    assert client.get("/api/jobs").json()["jobs"][0]["state"] != "done"
    row = next(r for r in _tiers(client)["ssd"]["agents"] if r["name"] == "local agent")
    assert row["error"] and "the tier marker of ssd is missing" in row["access"]
    # Write marker is the user saying this folder is the tier's storage now.
    assert client.post(f"/api/tiers/{_tier_id(client, 'ssd')}/marker").status_code == 200
    assert executor.read_storage(model)


def test_the_upgrade_keeps_a_root_only_where_the_local_agent_used_it(world):  # noqa: F811
    """A tier worked by a host agent with Local agent unticked: its old root was a path on
    that agent's host, so it is not kept as a local root. With Local agent ticked (the
    fallback) or with no agent it is kept."""
    client, settings, _ = world
    agent_id, _ = _add_agent(client, tiers=())
    old = {"host-only": (agent_id, False), "fallback": (agent_id, True), "nobody": (None, False)}
    with new_session() as session:
        for level, (name, (aid, local)) in enumerate(old.items(), start=5):
            session.add(Tier(name=name, level=level, role="ready", host="h", folder=None,
                             root="/Users/x/AI/models", agent_id=aid, local_agent=local))
        session.commit()
        session.execute(text("UPDATE tier SET folder = NULL, local_root = NULL "
                             "WHERE name IN ('host-only', 'fallback', 'nobody')"))
        session.commit()
    TestClient(create_app(settings))                         # the service starts: upgraded
    with new_session() as session:
        assert session.scalars(select(Agent)).one().id == agent_id
        got = {t.name: (t.local_root, t.folder) for t in session.scalars(select(Tier))
               if t.name in old}
        assert got == {"host-only": (None, "models"), "fallback": ("/Users/x/AI", "models"),
                       "nobody": ("/Users/x/AI", "models")}
        assert upgrade.tier_folders(session) == 0
    assert _tiers(client)["host-only"]["local_root"] is None
