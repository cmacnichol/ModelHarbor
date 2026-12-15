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
        ("mac-ssd", 1, "serving"), ("nas-flash", 2, "ready")]


def test_add_tier_and_reject_taken_level_or_name(client):
    body = {"name": "nas-archive", "level": 7, "role": "archive", "budget_gb": 2000}
    r = client.post("/api/tiers", json=body)
    assert r.status_code == 201 and r.json()["role"] == "archive"
    assert _tiers(client)["nas-flash"]["role"] == "ready"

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
    extra = client.post("/api/tiers", json={"name": "nas-slow", "level": 3}).json()["id"]
    assert client.patch(f"/api/tiers/{extra}", json={"level": 2}).status_code == 409
    r = client.patch(f"/api/tiers/{extra}", json={"level": 2, "swap": True})
    assert r.status_code == 200
    t = _tiers(client)
    assert (t["nas-slow"]["level"], t["nas-flash"]["level"]) == (2, 3)
    # A free level needs no swap; gaps are allowed.
    assert client.patch(f"/api/tiers/{flash}", json={"level": 9}).json()["level"] == 9
    # The serving tier must stay the hottest: swapping it away is refused, nothing changes.
    r = client.patch(f"/api/tiers/{extra}", json={"level": 1, "swap": True})
    assert r.status_code == 409 and "serving tier" in r.json()["detail"]
    assert _tiers(client)["mac-ssd"]["level"] == 1 and ssd


def test_roles_one_serving_one_archive_in_order(client):
    t = _tiers(client)
    ssd, flash = t["mac-ssd"]["id"], t["nas-flash"]["id"]
    # A second serving tier is refused.
    r = client.patch(f"/api/tiers/{flash}", json={"role": "serving"})
    assert r.status_code == 409 and "already the serving tier" in r.json()["detail"]
    # The archive tier must be the coldest.
    cold = client.post("/api/tiers", json={"name": "cold", "level": 8}).json()["id"]
    r = client.patch(f"/api/tiers/{flash}", json={"role": "archive"})
    assert r.status_code == 409 and "must be the coldest" in r.json()["detail"]
    assert client.patch(f"/api/tiers/{cold}", json={"role": "archive"}).json()["role"] == "archive"
    assert client.post("/api/tiers", json={"name": "x", "level": 9}).status_code == 409

    # Handing over serving: release the role, then give it to the new hottest tier.
    assert client.patch(f"/api/tiers/{ssd}", json={"role": "ready"}).status_code == 200
    r = client.post("/api/tiers/evaluate", json={"kind": "schedule"})
    assert r.status_code == 400 and "no serving tier" in r.json()["detail"]
    client.patch(f"/api/tiers/{flash}", json={"level": 1, "swap": True})
    assert client.patch(f"/api/tiers/{flash}", json={"role": "serving"}).status_code == 200
    assert client.post("/api/tiers/evaluate", json={"kind": "schedule"}).status_code == 200


def test_policy_follows_levels(client):
    t = _tiers(client)
    client.patch(f"/api/tiers/{t['mac-ssd']['id']}", json={"role": "ready"})
    client.patch(f"/api/tiers/{t['nas-flash']['id']}", json={"level": 1, "swap": True})
    client.patch(f"/api/tiers/{t['nas-flash']['id']}", json={"role": "serving"})
    client.post("/api/catalog/import/registry")  # pinned: assigned to the serving tier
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


def test_budget_null_clears_it_and_absent_keeps_it(client):
    """Issue 107: an explicit null clears the budget; leaving the field out changes nothing."""
    tid = _tiers(client)["nas-flash"]["id"]
    assert client.patch(f"/api/tiers/{tid}", json={"budget_gb": 0.05}).json()["budget_gb"] == 0.05
    r = client.patch(f"/api/tiers/{tid}", json={"name": "nas-fast"})
    assert r.status_code == 200 and r.json()["budget_gb"] == 0.05
    r = client.patch(f"/api/tiers/{tid}", json={"budget_gb": None})
    assert r.status_code == 200
    assert r.json()["budget_gb"] is None and r.json()["budget_bytes"] is None
    assert _tiers(client)["nas-fast"]["budget_gb"] is None
    # A null budget with a value elsewhere in the body still clears only the budget.
    client.patch(f"/api/tiers/{tid}", json={"budget_gb": 3})
    r = client.patch(f"/api/tiers/{tid}", json={"budget_gb": None, "high_water": 0.95})
    assert r.json()["budget_gb"] is None and r.json()["high_water"] == 0.95
    # Zero and negative budgets are still refused, not read as "clear".
    assert client.patch(f"/api/tiers/{tid}", json={"budget_gb": 0}).status_code == 422


def test_remove_rules(client):
    t = _tiers(client)
    session = next(get_session())
    flash = session.get(Tier, t["nas-flash"]["id"])
    art = Artifact(alias="a", repo="o/a", format="mlx", assigned_tier_id=t["mac-ssd"]["id"])
    session.add(Copy(artifact=art, tier=flash, path="/p", state=CopyState.verified))
    session.commit()

    r = client.delete(f"/api/tiers/{flash.id}")
    assert r.status_code == 409 and "holds 1 copies" in r.json()["detail"]

    r = client.delete(f"/api/tiers/{t['mac-ssd']['id']}")
    assert r.status_code == 409 and "assigned to mac-ssd" in r.json()["detail"]
    art.assigned_tier_id = None
    session.commit()
    assert client.delete(f"/api/tiers/{t['mac-ssd']['id']}").status_code == 204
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


def test_stored_timestamps_are_utc_and_idle_evaluation_works(client):
    """SQLite returns naive datetimes; the idle rule compares them with an aware now."""
    import datetime as dt

    session = next(get_session())
    tiers = session.scalars(select(Tier)).all()
    now = dt.datetime.now(dt.UTC)
    for name, used, landed in (("used", now - dt.timedelta(days=30), now - dt.timedelta(days=40)),
                               ("fresh", None, now - dt.timedelta(hours=1))):
        a = Artifact(alias=name, repo=f"o/{name}", format="mlx", total_bytes=10**9,
                     last_used=used)
        for t in tiers:
            session.add(Copy(artifact=a, tier=t, path="/p", state=CopyState.verified,
                             verified_at=landed))
    session.commit()
    session.expire_all()
    assert session.scalars(select(Artifact)).first().created.tzinfo is not None

    r = client.post("/api/tiers/evaluate", json={"kind": "schedule"})
    assert r.status_code == 200
    assert [(a["op"], a["alias"]) for a in r.json()["actions"]] == [("remove", "used")]


def test_the_archive_tier_warns_past_its_high_water_mark(client):
    body = {"name": "nas-archive", "level": 7, "role": "archive", "budget_gb": 10,
            "high_water": 0.5, "low_water": 0.4}
    archive = client.post("/api/tiers", json=body).json()
    assert archive["water_warning"] is None
    session = next(get_session())
    tier = session.get(Tier, archive["id"])
    art = Artifact(alias="a", repo="o/a", format="mlx", total_bytes=6 * 10**9)
    session.add(Copy(artifact=art, tier=tier, path="o/a", state=CopyState.verified))
    session.commit()
    t = _tiers(client)
    assert t["nas-archive"]["water_warning"] == (
        "nas-archive is past its high-water mark: 6.0 of 10.0 GB used")
    assert t["nas-flash"]["water_warning"] is None   # only the archive warns this way


def test_the_archive_tier_reads_the_free_space_an_agent_reports(client):
    from modelharbor.catalog.models import Agent

    archive = client.post("/api/tiers", json={"name": "nas-archive", "level": 7,
                                              "role": "archive"}).json()
    session = next(get_session())
    session.add(Agent(name="nas", token_sha256="0" * 64, tiers={
        "nas-archive": {"reached": True, "free": 5 * 10**9, "total": 100 * 10**9}}))
    session.commit()
    t = _tiers(client)["nas-archive"]
    assert t["id"] == archive["id"]
    assert (t["reported_free"], t["reported_total"]) == (5 * 10**9, 100 * 10**9)
    assert t["water_warning"] == ("nas-archive is past its high-water mark: its disk is 95% "
                                  "full, as an agent reports")


# ------------------------------------------------------------------ the admin token
TOKEN = "s3cret"


def _admin_calls(tier_id: int) -> list:
    """Every route that changes a tier, as (method, path, json)."""
    return [
        ("post", "/api/tiers", {"name": "nas-cold", "level": 5}),
        ("patch", f"/api/tiers/{tier_id}", {"name": "renamed"}),   # a harmless field too
        ("post", f"/api/tiers/{tier_id}/marker", None),
        ("delete", f"/api/tiers/{tier_id}", None),
    ]


def _send(client, method, path, body, headers=None):
    kw = {"headers": headers or {}}
    if body is not None:
        kw["json"] = body
    return getattr(client, method)(path, **kw)


def _local_tier(client, tmp_path) -> int:
    """A tier the local agent works, in an empty folder: Write marker can succeed."""
    root = tmp_path / "scratch-tier"
    root.mkdir()
    # Its root on this machine comes from harbor.yml, by name (it is renamed below).
    for name in ("scratch", "renamed"):
        client.app.state.settings.local_roots[name] = str(tmp_path)
    r = client.post("/api/tiers", json={"name": "scratch", "level": 6,
                                        "folder": "scratch-tier", "local_agent": True})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_with_an_admin_token_every_tier_change_needs_it(client, tmp_path, monkeypatch):
    tid = _local_tier(client, tmp_path)
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)
    for method, path, body in _admin_calls(tid):
        for headers in (None, {"X-Admin-Token": "wrong"}, {"Authorization": "Bearer wrong"}):
            r = _send(client, method, path, body, headers)
            assert r.status_code == 401, (method, path, headers, r.text)
            assert r.json()["detail"] == "this needs the admin token"
    # Nothing changed.
    assert set(_tiers(client)) == {"mac-ssd", "nas-flash", "scratch"}
    assert _tiers(client)["scratch"]["marker_written"] is False

    for method, path, body in _admin_calls(tid):
        r = _send(client, method, path, body, {"X-Admin-Token": TOKEN})
        assert r.status_code in (200, 201, 204), (method, path, r.text)
    assert set(_tiers(client)) == {"mac-ssd", "nas-flash", "nas-cold"}
    # A bearer token works as well.
    cold = _tiers(client)["nas-cold"]["id"]
    r = client.patch(f"/api/tiers/{cold}", json={"budget_gb": 10},
                     headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.json()["budget_gb"] == 10


def test_with_an_admin_token_reading_and_evaluate_stay_open(client, monkeypatch):
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)
    assert client.get("/api/tiers").status_code == 200
    r = client.post("/api/tiers/evaluate", json={"kind": "schedule"})
    assert r.status_code == 200 and "actions" in r.json()


def test_without_an_admin_token_tier_changes_need_none(client, tmp_path, monkeypatch):
    monkeypatch.delenv("MODELHARBOR_ADMIN_TOKEN", raising=False)
    tid = _local_tier(client, tmp_path)
    for method, path, body in _admin_calls(tid):
        r = _send(client, method, path, body)
        assert r.status_code in (200, 201, 204), (method, path, r.text)
    assert set(_tiers(client)) == {"mac-ssd", "nas-flash", "nas-cold"}