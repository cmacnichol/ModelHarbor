"""A dependency follows the models that use it: its tier is the hottest of theirs, and it
cannot be assigned on its own."""

from __future__ import annotations

from sqlalchemy import select

from modelharbor.catalog.importer import supersede
from modelharbor.catalog.models import Artifact, Dependency, DependencyKind
from modelharbor.db import new_session


def _arts(client) -> dict[str, dict]:
    return {a["label"]: a for a in client.get("/api/catalog/artifacts").json()}


def _tier(client, name: str) -> int:
    return next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == name)


def _assign(client, alias: str, tier: str | None):
    art = _arts(client)[alias]
    return client.patch(f"/api/catalog/artifacts/{art['id']}",
                        json={"assigned_tier_id": _tier(client, tier) if tier else None})


def test_a_dependency_takes_its_models_tier_and_says_whom_it_follows(client):
    client.post("/api/catalog/import/registry")
    arts = _arts(client)
    assert arts["big-draft"]["follows"] == ["big"] and arts["big"]["follows"] == []

    for tier, policy in (("nas-flash", "nas-only"), (None, "cached"), ("mac-ssd", "pinned")):
        assert _assign(client, "big", tier).status_code == 200
        draft = _arts(client)["big-draft"]
        assert (draft["assigned_tier"], draft["storage_policy"]) == (tier, policy)


def test_a_dependency_cannot_be_assigned_or_moved_on_its_own(client):
    client.post("/api/catalog/import/registry")
    r = _assign(client, "big-draft", "nas-flash")
    assert r.status_code == 409 and "follows big" in r.json()["detail"]
    assert _arts(client)["big-draft"]["assigned_tier"] == "mac-ssd"
    for assign in (True, False):
        r = client.post("/api/moves", json={"artifact": "big-draft", "tier": "nas-flash",
                                            "assign": assign})
        assert r.status_code == 409 and "follows big" in r.json()["detail"], r.text
    # Its note and protected flag are still its own.
    draft = _arts(client)["big-draft"]
    r = client.patch(f"/api/catalog/artifacts/{draft['id']}", json={"protected": True})
    assert r.status_code == 200 and r.json()["protected"]


def test_a_shared_dependency_stays_where_the_hottest_model_needs_it(client):
    client.post("/api/catalog/import/registry")
    with new_session() as session:
        draft = session.scalars(select(Artifact).where(Artifact.alias == "big-draft")).one()
        other = Artifact(alias="other", repo="org/other", format="mlx")
        other.dependencies.append(Dependency(requires=draft, kind=DependencyKind.draft))
        session.add(other)
        session.commit()
    assert _arts(client)["big-draft"]["follows"] == ["big", "other"]
    # "other" is automatic, "big" pinned: the draft stays on the serving tier.
    assert _arts(client)["big-draft"]["assigned_tier"] == "mac-ssd"
    _assign(client, "big", "nas-flash")
    assert _arts(client)["big-draft"]["assigned_tier"] is None   # automatic beats ready
    _assign(client, "other", "nas-flash")
    assert _arts(client)["big-draft"]["assigned_tier"] == "nas-flash"


def test_a_dependency_without_current_models_is_assigned_on_its_own_again(client):
    client.post("/api/catalog/import/registry")
    with new_session() as session:
        big = session.scalars(select(Artifact).where(Artifact.alias == "big")).one()
        new = supersede(session, big)
        new.revision = "d" * 40
        new.dependencies.clear()          # the newer revision needs no draft
        session.commit()
    draft = _arts(client)["big-draft"]
    assert draft["follows"] == []
    assert _assign(client, "big-draft", "nas-flash").status_code == 200
    assert _arts(client)["big-draft"]["assigned_tier"] == "nas-flash"
