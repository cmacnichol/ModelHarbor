"""User-managed tiers: add, rename, re-level (Tier 1-10, swap), remove."""

from __future__ import annotations

from sqlalchemy import select

from modelharbor.catalog.models import Artifact, Copy, CopyState, Tier
from modelharbor.db import get_session


def _tiers(client) -> dict[str, dict]:
    return {t["name"]: t for t in client.get("/api/tiers").json()}


def test_config_seeds_tiers_with_levels_and_roles(client):
    tiers = client.get("/api/tiers").json()
    assert [(t["name"], t["level"], t["role"]) for t in tiers] == [
        ("mac-ssd", 1, "serving"), ("nas-flash", 2, "archive")]


def test_add_tier_and_reject_taken_level_or_name(client):
    r = client.post("/api/tiers", json={"name": "nas-archive", "level": 7, "budget_gb": 2000})
    assert r.status_code == 201 and r.json()["role"] == "archive"
    assert _tiers(client)["nas-flash"]["role"] == "intermediate"

    assert client.post("/api/tiers", json={"name": "x", "level": 7}).status_code == 409
    assert client.post("/api/tiers", json={"name": "nas-flash", "level": 4}).status_code == 409
    assert client.post("/api/tiers", json={"name": "x", "level": 11}).status_code == 422
    assert client.post("/api/tiers", json={"name": "x", "level": 0}).status_code == 422
    bad_marks = {"name": "x", "level": 4, "high_water": 0.5, "low_water": 0.6}
    r = client.post("/api/tiers", json=bad_marks)
    assert r.status_code == 422


def test_rename_keeps_copies(client):
    session = next(get_session())
    tier = session.scalars(select(Tier).where(Tier.name == "nas-flash")).one()
    art = Artifact(alias="a", repo="o/a", format="mlx", total_bytes=10**9)
    session.add(Copy(artifact=art, tier=tier, path="/p", state=CopyState.verified))
    session.commit()

    r = client.patch(f"/api/tiers/{tier.id}", json={"name": "nas-fast"})
    assert r.status_code == 200 and r.json()["copies"] == 1
    arts = client.get("/api/catalog/artifacts").json()
    assert arts[0]["copies"][0]["tier"] == "nas-fast"


def test_level_change_conflicts_unless_swapped(client):
    t = _tiers(client)
    ssd, flash = t["mac-ssd"]["id"], t["nas-flash"]["id"]
    assert client.patch(f"/api/tiers/{flash}", json={"level": 1}).status_code == 409
    r = client.patch(f"/api/tiers/{flash}", json={"level": 1, "swap": True})
    assert r.status_code == 200
    t = _tiers(client)
    assert (t["nas-flash"]["level"], t["mac-ssd"]["level"]) == (1, 2)
    assert t["nas-flash"]["role"] == "serving"
    # A free level needs no swap; gaps are allowed.
    assert client.patch(f"/api/tiers/{ssd}", json={"level": 9}).json()["level"] == 9


def test_policy_follows_levels(client):
    client.post("/api/catalog/import/registry")
    t = _tiers(client)
    client.patch(f"/api/tiers/{t['nas-flash']['id']}", json={"level": 1, "swap": True})
    session = next(get_session())
    ssd = session.scalars(select(Tier).where(Tier.name == "mac-ssd")).one()
    for a in session.scalars(select(Artifact)):
        session.add(Copy(artifact=a, tier=ssd, path="/p", state=CopyState.verified))
    session.commit()
    # mac-ssd is now the colder tier: pinned artifacts must be promoted to nas-flash.
    prop = client.post("/api/tiers/evaluate", json={"kind": "schedule"}).json()
    targets = {(a["op"], a["tier"], a["source_tier"]) for a in prop["actions"]}
    assert targets == {("copy", "nas-flash", "mac-ssd")}


def test_budget_can_be_cleared(client):
    tid = _tiers(client)["nas-flash"]["id"]
    r = client.patch(f"/api/tiers/{tid}", json={"clear_budget": True})
    assert r.json()["budget_gb"] is None and r.json()["budget_bytes"] is None


def test_remove_rules(client):
    t = _tiers(client)
    session = next(get_session())
    flash = session.get(Tier, t["nas-flash"]["id"])
    art = Artifact(alias="a", repo="o/a", format="mlx", preferred_tier_id=t["mac-ssd"]["id"])
    session.add(Copy(artifact=art, tier=flash, path="/p", state=CopyState.verified))
    session.commit()

    r = client.delete(f"/api/tiers/{flash.id}")
    assert r.status_code == 409 and "holds 1 copies" in r.json()["detail"]

    assert client.delete(f"/api/tiers/{t['mac-ssd']['id']}").status_code == 204
    session.expire_all()
    assert session.get(Artifact, art.id).preferred_tier_id is None
    assert client.delete("/api/tiers/999").status_code == 404

    session.delete(session.scalars(select(Copy)).one())
    session.commit()
    r = client.delete(f"/api/tiers/{flash.id}")
    assert r.status_code == 409 and "at least one" in r.json()["detail"]


def test_seed_only_when_empty(client, settings):
    from modelharbor.db import new_session
    from modelharbor.tiers.store import seed_from_config

    tid = _tiers(client)["nas-flash"]["id"]
    client.patch(f"/api/tiers/{tid}", json={"name": "renamed"})
    with new_session() as session:
        assert seed_from_config(session, settings) == 0
    assert set(_tiers(client)) == {"mac-ssd", "renamed"}
