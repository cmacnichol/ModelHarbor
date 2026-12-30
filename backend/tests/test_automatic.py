"""Setting several models to automatic at once: the preview and the change itself
(docs/tiering.md, "Setting several to automatic")."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from test_access import _snapshot
from test_automation import LONG_AGO, _add, _set
from test_automation import env as env  # noqa: PLC0414  (a fixture)

from modelharbor.api import catalog as catalog_api
from modelharbor.catalog.follow import becoming_automatic
from modelharbor.catalog.models import (
    Artifact,
    Dependency,
    DependencyKind,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.state import artifact_views, as_automatic

URL = "/api/catalog/automatic"


def _assign(tier: str, *ids: int, by_user: bool = True) -> None:
    with new_session() as session:
        to = session.scalars(select(Tier).where(Tier.name == tier)).one()
        for i in ids:
            session.get(Artifact, i).assign(to, by_user=by_user)
        session.commit()


def _settle() -> None:
    """The pass the worker makes, without an agent running anything."""
    with new_session() as session:
        jobq.reconcile(session)


def _use(client, *aliases: str) -> None:
    for alias in aliases:
        assert client.post("/api/usage", json={"artifact": alias}).status_code == 204


def _tiers_of(client) -> dict[str, str | None]:
    return {a["label"]: a["assigned_tier"] for a in client.get("/api/catalog/artifacts").json()}


def _jobs() -> dict[int, tuple[str, str, str, str, str]]:
    with new_session() as session:
        return {j.id: (j.op, j.artifact.label, j.tier.name, j.rule, j.state.value)
                for j in session.scalars(select(TransferJob).order_by(TransferJob.id))}


def _actions(p: dict) -> set[tuple[str, str, str, str, str]]:
    return {(a["op"], a["artifact"], a["tier"], a["rule"], a["start"]) for a in p["actions"]}


def _preview(client, *ids: int) -> dict:
    """The preview, which writes nothing at all, not even a statement that locks a row."""
    before, written = _snapshot(), []

    def note(_conn, _cursor, statement, *_):
        if not statement.lstrip().upper().startswith(("SELECT", "PRAGMA")) \
                or "FOR UPDATE" in statement.upper():
            written.append(statement)

    event.listen(Engine, "before_cursor_execute", note)
    try:
        r = client.get(URL, params={"ids": list(ids)})
    finally:
        event.remove(Engine, "before_cursor_execute", note)
    assert r.status_code == 200, r.text
    assert written == [] and _snapshot() == before
    return r.json()


def _apply(client, *ids: int) -> dict:
    """Preview, then change, and check that the pass did exactly what the preview said."""
    _settle()
    p = _preview(client, *ids)
    before = _jobs()
    r = client.post(URL, json={"ids": list(ids)})
    assert r.status_code == 200, r.text
    after = _jobs()
    start = {"queued": "now", "proposed": "approval"}
    assert _actions(p) - {a for a in _actions(p) if a[4] == "later"} == {
        (*j[:4], start[j[4]]) for i, j in after.items() if before.get(i) != j
        and j[4] in start}
    assert {(w["op"], w["artifact"], w["tier"], w["state"]) for w in p["withdrawn"]} == {
        (*before[i][:3], before[i][4]) for i, j in after.items()
        if i in before and before[i] != j and j[4] == "cancelled"}
    return p


# ------------------------------------------------------------------ what it would do
def test_a_recently_used_model_is_copied_at_once_with_demand_automatic(env):
    client, _, _ = env
    _set(client, demand="auto")
    used, other = _add("used"), _add("other")
    _assign("flash", used, other)
    _use(client, "used")
    p = _apply(client, used, other)
    assert [m["label"] for m in p["models"]] == ["used", "other"]
    assert _actions(p) == {("copy", "used", "ssd", "demand", "now")}
    assert p["actions"][0]["source_tier"] == "flash" and p["actions"][0]["bytes"] == 2048
    assert _tiers_of(client) == {"used": None, "other": None}


def test_a_rule_that_only_proposes_leaves_the_copy_to_the_user(env):
    client, _, _ = env
    used = _add("used")
    _assign("flash", used)
    _use(client, "used")
    assert _actions(_apply(client, used)) == {("copy", "used", "ssd", "demand", "approval")}


def test_with_pressure_automatic_the_copy_pushes_another_model_off(env):
    client, _, _ = env
    _set(client, demand="auto", pressure="auto", idle="off")
    used = _add("used")
    _assign("flash", used)
    for i in range(4):
        _add(f"there{i}", on=("ssd", "flash"), hot_since=utcnow() - dt.timedelta(hours=9 - i))
    _use(client, "used")
    p = _apply(client, used)
    assert p["pressure"] == "auto"
    assert ("copy", "used", "ssd", "demand", "now") in _actions(p)
    assert ("remove", "there0", "ssd", "pressure", "now") in _actions(p)


def test_a_full_serving_tier_refuses_the_copy_without_pressure(env):
    client, _, _ = env
    _set(client, demand="auto", idle="off", pressure="off")
    used = _add("used")
    _assign("flash", used)
    for i in range(4):
        _add(f"there{i}", on=("ssd", "flash"), hot_since=utcnow())
    _use(client, "used")
    p = _apply(client, used)
    assert p["actions"] == []
    [block] = p["blocked"]
    assert (block["op"], block["artifact"], block["tier"]) == ("copy", "used", "ssd")
    assert "only while the pressure rule is automatic" in block["reason"]


@pytest.mark.parametrize("mode, start", [("auto", "now"), ("propose", "approval")])
def test_a_model_assigned_to_the_serving_tier_can_be_taken_off_it(env, mode, start):
    client, _, _ = env
    _set(client, idle=mode)
    old, lone = _add("old", on=("ssd", "flash"), hot_since=LONG_AGO), _add(
        "lone", on=("ssd", "archive"), hot_since=LONG_AGO)
    _assign("ssd", old, lone)
    p = _apply(client, old, lone)
    assert _actions(p) == {("remove", "old", "ssd", "idle", start),
                           ("copy", "lone", "flash", "idle", start)}   # the removal follows it
    assert "to take it off ssd" in next(a["reason"] for a in p["actions"] if a["op"] == "copy")


def test_pressure_takes_a_model_off_that_was_assigned_there(env):
    client, _, _ = env
    _set(client, idle="off", pressure="auto")
    ids = [_add(f"m{i}", on=("ssd", "flash"), hot_since=utcnow() - dt.timedelta(hours=9 - i))
           for i in range(5)]
    _assign("ssd", *ids)
    p = _apply(client, *ids[:2])
    assert _actions(p) == {("remove", m, "ssd", "pressure", "now") for m in ("m0", "m1")}


def test_a_queued_copy_the_assignment_wanted_is_withdrawn(env):
    client, _, _ = env
    a, b = _add("a"), _add("b")
    _assign("ssd", a, b)
    p = _apply(client, a)   # `b` keeps its queued copy
    assert p["withdrawn"] == [{"op": "copy", "artifact": "a", "tier": "ssd", "state": "queued"}]
    assert p["actions"] == []
    assert [j[4] for j in _jobs().values()] == ["cancelled", "queued"]


def test_a_queued_job_another_rule_still_wants_is_not_mentioned(env):
    client, _, _ = env
    used = _add("used")
    _assign("ssd", used)
    _use(client, "used")
    p = _apply(client, used)   # demand only proposes, but the queued job stands
    assert p["actions"] == p["withdrawn"] == []
    assert [j[4] for j in _jobs().values()] == ["queued"]


def test_what_the_rules_do_anyway_is_not_shown(env):
    """`stale` waits for its next pass; the change has nothing to do with it."""
    client, _, _ = env
    _set(client, idle="auto")
    a = _add("a")
    _assign("flash", a)
    _add("stale", on=("ssd", "flash"), hot_since=LONG_AGO)
    p = _preview(client, a)
    assert p["allowed"] and p["actions"] == p["blocked"] == p["withdrawn"] == p["warnings"] == []


def test_what_does_not_start_now_says_why(env):
    client, _, _ = env
    now = dt.datetime.now()
    _set(client, idle="auto", window_start=(now + dt.timedelta(hours=2)).strftime("%H:%M"),
         window_end=(now + dt.timedelta(hours=3)).strftime("%H:%M"))
    old = _add("old", on=("ssd", "flash"), hot_since=LONG_AGO)
    _assign("ssd", old)
    [a] = _apply(client, old)["actions"]
    assert (a["start"], a["note"]) == ("later", "it starts once the housekeeping window opens")
    assert _jobs() == {}

    _set(client, idle="propose", window_start=None, window_end=None)
    _settle()
    [job] = _jobs()
    assert client.post(f"/api/jobs/{job}/cancel").status_code == 200
    _assign("ssd", old)
    [a] = _apply(client, old)["actions"]
    assert (a["start"], a["note"]) == ("later", "dismissed or cancelled less than 7 days ago")
    _assign("ssd", old)
    with new_session() as session:
        session.get(TransferJob, job).state = JobState.failed
        session.commit()
    [a] = _apply(client, old)["actions"]
    assert a["start"] == "later" and "waits for Retry" in a["note"]


def test_a_dependency_follows_and_is_named(env):
    client, _, _ = env
    _set(client, demand="auto")
    user, draft, deeper = (_add(x, size=1000) for x in ("user", "draft", "deeper"))
    pinned, shared = (_add(x, on=("ssd", "flash"), size=1000, hot_since=utcnow())
                      for x in ("pinned", "shared"))
    with new_session() as session:
        for a, d in ((user, draft), (user, shared), (pinned, shared), (draft, deeper)):
            session.add(Dependency(artifact_id=a, requires_id=d, kind=DependencyKind.draft))
        session.commit()
    _assign("flash", user)
    _assign("ssd", pinned)
    _use(client, "user")
    assert _tiers_of(client)["deeper"] == "flash"
    with new_session() as session:
        expected = {v.alias: v for v in artifact_views(session)}
        follow = becoming_automatic(session, {user})
        assert follow == {draft, deeper} and not session.dirty
    p = _apply(client, user)
    assert p["dependencies"] == ["deeper", "draft"]
    assert _actions(p) == {("copy", x, "ssd", "demand", "now")
                           for x in ("user", "draft", "deeper")}
    assert _tiers_of(client) == {"user": None, "draft": None, "deeper": None,
                                 "pinned": "ssd", "shared": "ssd"}
    with new_session() as session:   # the views the preview judged by are the real ones
        for v in artifact_views(session):
            if v.alias in ("user", "draft", "deeper"):
                v.pending_copies = set()
                assert v == as_automatic(expected[v.alias])


def test_it_counts_the_models_only_the_archive_has_and_their_updates(env):
    client, _, _ = env
    cold, both = _add("cold", on=("archive",)), _add("both", on=("flash", "archive"))
    _assign("archive", cold)
    _assign("flash", both)
    with new_session() as session:
        session.get(Artifact, cold).update_state = "retired"
        session.commit()
    p = _preview(client, cold, both)
    assert (p["archive_only"], p["updates"]) == (["cold"], ["cold"])
    _set(client, update="off")
    assert _preview(client, cold, both)["updates"] == []


# ------------------------------------------------------------------ doing it
def test_one_refused_model_refuses_them_all(env):
    client, _, _ = env
    good, auto_, old, gone, dep = (_add(x) for x in ("good", "auto", "old", "gone", "dep"))
    _assign("flash", good, old, gone)
    with new_session() as session:
        session.get(Artifact, old).superseded_by_id = auto_
        session.get(Artifact, gone).removed_at = utcnow()
        session.add(Dependency(artifact_id=good, requires_id=dep, kind=DependencyKind.draft))
        session.commit()
    before = _snapshot()
    for bad, why in ((auto_, "auto is already automatic"), (old, "superseded"),
                     (gone, "was removed from the library"), (999, "no artifact 999"),
                     (dep, "dep is a dependency and follows good")):
        p = _preview(client, good, bad)
        assert not p["allowed"] and p["actions"] == []
        assert len(p["refusals"]) == 1 and why in p["refusals"][0]
        r = client.post(URL, json={"ids": [good, bad]})
        assert r.status_code == 409 and why in r.json()["detail"]
        assert _snapshot() == before
    assert client.post(URL, json={"ids": []}).status_code == 422
    assert client.post(URL, json={"ids": [good, good]}).json() == {"models": ["good"]}


def test_the_rules_are_evaluated_once_and_the_user_did_it(env, monkeypatch):
    client, _, _ = env
    ids = [_add("a"), _add("b"), _add("c")]
    _assign("archive", *ids)
    calls = []
    real = catalog_api.reconcile
    monkeypatch.setattr(catalog_api, "reconcile", lambda *a: calls.append("pass") or real(*a))
    monkeypatch.setattr(catalog_api, "wake", lambda *a: calls.append("wake"))
    assert client.post(URL, json={"ids": ids}).json() == {"models": ["a", "b", "c"]}
    assert calls == ["pass", "wake"]
    with new_session() as session:
        for i in ids:
            art = session.get(Artifact, i)
            assert art.assigned_tier_id is None and art.retired_by_user is None
