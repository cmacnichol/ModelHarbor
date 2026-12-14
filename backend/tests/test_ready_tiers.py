"""Several ready tiers (issue 75, part 2; docs/tiering.md, "Several ready tiers").

Four tiers: the serving tier, a fast ready tier (level 2, a drive attached to the inference
host), a slower ready tier (level 3, a NAS share) and the archive. Promotion copies from the
hottest ready copy an agent can copy from; taking an artifact off the serving tier lands on
the hottest ready tier with room; the archive keeps its copy throughout.

The pure engine first, then through the HTTP API with the local agent, where the transfer
job records the source copy it reads."""

from __future__ import annotations

import datetime as dt
import hashlib

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select

from modelharbor.agent.local import Worker, copy_dir
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Tier,
    utcnow,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers.policy import ArtifactView, Move, TierSpec, Trigger, evaluate
from modelharbor.tiers.state import copy_routing

GB = 1_000_000_000
NOW = dt.datetime(2026, 12, 12, tzinfo=dt.UTC)
OLD = NOW - dt.timedelta(days=60)
TIERS = [
    TierSpec("serve", 1, 100 * GB, 0.90, 0.75, "serving"),
    TierSpec("fast", 2, 200 * GB, 0.90, 0.80),
    TierSpec("slow", 3, 800 * GB, 0.90, 0.80),
    TierSpec("cold", 4, None, role="archive"),
]
BOTH = {"fast": "verified", "slow": "verified", "cold": "verified"}
NO_FAST = {("fast", "serve"): "no agent reads fast and writes serve"}


def art(alias, gb=10, policy="cached", copies=None, **kw):
    return ArtifactView(alias, int(gb * GB), policy, dict(copies or BOTH), **kw)


def copies(p):
    return [(a.op, a.alias, a.tier, a.source_tier) for a in p.actions]


def blocked(p):
    return {(b.op, b.alias, b.tier): b.reason for b in p.blocked}


DEMAND = Trigger("demand", ("m",))
PIN = Trigger("assignment")
REQUEST = Trigger("automation", moves=(Move("m", "serve", asked_by="api"),))
AUTO_DEMAND = Trigger("automation", ("m",), rules=frozenset({"demand"}))


# ------------------------------------------------------------------ promotion source
@pytest.mark.parametrize("trigger,policy", [
    (DEMAND, "cached"), (AUTO_DEMAND, "cached"), (PIN, "pinned"), (REQUEST, "cached"),
    (Trigger("manual", ("m",), "promote"), "cached"),
])
def test_promotion_copies_from_the_hottest_ready_copy(trigger, policy):
    p = evaluate(TIERS, [art("m", policy=policy)], trigger, NOW)
    assert copies(p) == [("copy", "m", "serve", "fast")]


def test_promotion_uses_the_colder_ready_copy_when_only_it_has_one():
    a = art("m", copies={"fast": "partial", "slow": "verified", "cold": "verified"})
    p = evaluate(TIERS, [a], DEMAND, NOW)
    assert copies(p) == [("copy", "m", "serve", "slow")]


def test_promotion_prefers_a_ready_copy_to_the_archive_copy():
    a = art("m", copies={"slow": "verified", "cold": "verified"})
    assert copies(evaluate(TIERS, [a], DEMAND, NOW)) == [("copy", "m", "serve", "slow")]
    a = art("m", copies={"cold": "verified"})
    assert copies(evaluate(TIERS, [a], DEMAND, NOW)) == [("copy", "m", "serve", "cold")]


@pytest.mark.parametrize("trigger,policy", [
    (DEMAND, "cached"), (PIN, "pinned"), (REQUEST, "cached"),
])
def test_promotion_passes_over_a_ready_copy_no_agent_copies_from(trigger, policy):
    # The hottest ready copy cannot be read by any agent that writes the serving tier: the
    # next one is used, rather than a job that waits for an agent that never comes.
    p = evaluate(TIERS, [art("m", policy=policy)], trigger, NOW, no_copy=NO_FAST)
    assert copies(p) == [("copy", "m", "serve", "slow")]


def test_promotion_with_no_usable_source_names_the_hottest_and_waits():
    # No route from any copy: the copy is still planned from the hottest (it waits with the
    # routing's reason); a copy to a hotter tier is never replaced by a download.
    no_copy = {(t, "serve"): f"no agent reads {t} and writes serve"
               for t in ("fast", "slow", "cold")}
    p = evaluate(TIERS, [art("m")], DEMAND, NOW, no_copy=no_copy)
    assert copies(p) == [("copy", "m", "serve", "fast")]


def test_promotion_from_the_archive_when_no_ready_copy_is_routed():
    no_copy = {(t, "serve"): f"no agent reads {t} and writes serve" for t in ("fast", "slow")}
    p = evaluate(TIERS, [art("m")], DEMAND, NOW, no_copy=no_copy)
    assert copies(p) == [("copy", "m", "serve", "cold")]


# ------------------------------------------------------------------ demotion landing
def test_taking_off_lands_on_the_hottest_ready_tier():
    a = art("m", copies={"serve": "verified", "cold": "verified"}, last_used=OLD)
    p = evaluate(TIERS, [a], Trigger("idle"), NOW)
    assert [(x.op, x.tier, x.source_tier, x.rule) for x in p.actions] == [
        ("copy", "fast", "serve", "idle")]
    a.copies["fast"] = "verified"  # a later pass, once that copy is verified
    assert copies(evaluate(TIERS, [a], Trigger("idle"), NOW)) == [
        ("remove", "m", "serve", None)]


def test_taking_off_lands_on_the_next_ready_tier_when_the_hottest_has_no_room():
    tiers = [TIERS[0], TierSpec("fast", 2, 10 * GB, 0.90, 0.80), *TIERS[2:]]
    a = art("m", 20, copies={"serve": "verified", "cold": "verified"}, last_used=OLD)
    p = evaluate(tiers, [a], Trigger("idle"), NOW)
    assert [(x.op, x.tier) for x in p.actions] == [("copy", "slow")]


NO_SERVE_FAST = {("serve", "fast"): "no agent reads serve and writes fast"}


@pytest.mark.parametrize("trigger", [Trigger("idle"), Trigger("watermark")])
def test_taking_off_lands_on_a_colder_ready_tier_an_agent_copies_to(trigger):
    # Issue 90: no configured agent copies serve -> fast, so the hottest ready tier with a
    # copy route is chosen and gets an ordinary copy, rather than a download to fast.
    a = art("m", 95, copies={"serve": "verified"}, last_used=OLD)
    p = evaluate(TIERS, [a], trigger, NOW, no_copy=NO_SERVE_FAST)
    assert [(x.op, x.tier, x.source_tier, x.rule) for x in p.actions] == [
        ("copy", "slow", "serve", trigger.kind.replace("watermark", "pressure"))]


def test_taking_off_lands_where_the_archive_copy_can_be_copied_from():
    # The route may start at any verified copy the copy reads, not only the serving one.
    a = art("m", copies={"serve": "verified", "cold": "verified"}, last_used=OLD)
    p = evaluate(TIERS, [a], Trigger("idle"), NOW, no_copy=NO_SERVE_FAST)
    assert copies(p) == [("copy", "m", "fast", "cold")]


def test_taking_off_prefers_a_routed_tier_with_room():
    four = [*TIERS[:2], TierSpec("slow", 3, 10 * GB, 0.90, 0.80),
            TierSpec("slower", 4, 800 * GB, 0.90, 0.80), TierSpec("cold", 5, None, role="archive")]
    a = art("m", 20, copies={"serve": "verified"}, last_used=OLD)
    p = evaluate(four, [a], Trigger("idle"), NOW, no_copy=NO_SERVE_FAST)
    assert copies(p) == [("copy", "m", "slower", "serve")]   # slow has no room


def test_taking_off_skips_a_ready_tier_no_agent_writes():
    # Review of PR 171: `no_copy` leaves out a pair whose destination no configured agent
    # writes (no download could run there either), so its absence proves no route. The
    # routes some agent does copy by are a separate input: `slow` has none and is skipped.
    four = [*TIERS[:3], TierSpec("slower", 4, 800 * GB, 0.90, 0.80),
            TierSpec("cold", 5, None, role="archive")]
    routes = frozenset({("serve", "slower"), ("serve", "cold")})
    a = art("m", copies={"serve": "verified"}, last_used=OLD)
    p = evaluate(four, [a], Trigger("idle"), NOW, no_copy=NO_SERVE_FAST, copy_routes=routes)
    assert copies(p) == [("copy", "m", "slower", "serve")]


def test_taking_off_with_no_routed_ready_tier_proposes_the_download_as_before():
    no_copy = {("serve", t): f"no agent reads serve and writes {t}" for t in ("fast", "slow")}
    a = art("m", copies={"serve": "verified"}, last_used=OLD)
    p = evaluate(TIERS, [a], Trigger("idle"), NOW, no_copy=no_copy)
    assert [(x.op, x.tier, x.rule) for x in p.actions] == [("download", "fast", "redownload")]


@pytest.mark.parametrize("ready", ["fast", "slow"])
def test_taking_off_makes_no_extra_copy_when_a_ready_tier_has_one(ready):
    a = art("m", copies={"serve": "verified", ready: "verified", "cold": "verified"},
            last_used=OLD)
    for trigger in (Trigger("idle"), Trigger("watermark")):
        if trigger.kind == "watermark":
            a.bytes = 95 * GB  # past the serving tier's high-water mark
        p = evaluate(TIERS, [a], trigger, NOW)
        assert copies(p) == [("remove", "m", "serve", None)]


def test_pressure_takes_off_to_the_hottest_ready_tier():
    arts = [art(f"m{i}", 20, copies={"serve": "verified", "cold": "verified"},
                last_used=NOW - dt.timedelta(days=i)) for i in range(5)]
    p = evaluate(TIERS, arts, Trigger("watermark"), NOW)
    assert [(a.op, a.alias, a.tier) for a in p.actions] == [
        ("copy", "m4", "fast"), ("copy", "m3", "fast")]


def test_assigned_back_to_automatic_leaves_by_the_rules_like_any_cached_artifact():
    # An artifact the user sets back to automatic is cached; idle then takes it off, to the
    # hottest ready tier.
    a = art("m", copies={"serve": "verified", "cold": "verified"}, last_used=OLD)
    trig = Trigger("automation", rules=frozenset({"idle"}))
    assert copies(evaluate(TIERS, [a], trig, NOW)) == [("copy", "m", "fast", "serve")]


# ------------------------------------------------------------------ archive and guards
def test_the_archive_copy_stays_and_nothing_demotes_between_ready_tiers():
    arts = [art("both", 10, last_used=OLD),
            art("hot", 10, copies={"serve": "verified", **BOTH}, last_used=OLD),
            art("new", 10, copies={"fast": "verified"})]
    trig = Trigger("automation", rules=frozenset({"idle", "pressure", "archive", "demand"}))
    p = evaluate(TIERS, arts, trig, NOW)
    assert copies(p) == [("remove", "hot", "serve", None),
                         ("copy", "new", "cold", "fast")]
    assert not any(a.op == "remove" and a.tier in ("fast", "slow", "cold") for a in p.actions)


def test_guards_still_hold_with_two_ready_tiers():
    arts = [art("used", 10, copies={"serve": "verified", **BOTH}, in_use=True, last_used=OLD),
            art("pin", 10, "pinned", copies={"serve": "verified", **BOTH})]
    p = evaluate(TIERS, arts, Trigger("idle"), NOW)
    assert copies(p) == []
    assert blocked(p)[("remove", "used", "serve")] == "in use"


# ------------------------------------------------------------------ through the API
def _data(alias: str, size: int = 2048) -> bytes:
    return (alias.encode() * (size // len(alias) + 1))[:size]


@pytest.fixture
def env(tmp_path):
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=0.00001, local_agent=True)
               for i, (n, r) in enumerate((("serve", "serving"), ("fast", "ready"),
                                           ("slow", "ready"), ("cold", "archive")), start=1)],
    )
    s.llm.enabled = False
    client = TestClient(create_app(s))
    body = client.get("/api/automation").json()["settings"] | {
        "archive": "off", "idle": "off", "pressure": "off",
        "requests": {"ui": "auto", "api": "auto", "agent": "auto", "mcp": "auto"}}
    assert client.put("/api/automation", json=body).status_code == 200
    return client, Worker(s)


def _add(alias: str, on: tuple[str, ...]) -> None:
    data = _data(alias)
    with new_session() as session:
        a = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision="a" * 40,
                     total_bytes=len(data), source="huggingface")
        a.files.append(ArtifactFile(path="model.safetensors", size=len(data),
                                    sha256=hashlib.sha256(data).hexdigest()))
        for name in on:
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            target = copy_dir(tier, a) / "model.safetensors"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            session.add(Copy(artifact=a, tier=tier, path=str(copy_dir(tier, a)),
                             state=CopyState.verified, verified_at=utcnow()))
        session.commit()


def _promote(client, alias: str) -> dict:
    r = client.post("/api/moves", json={"artifact": alias, "tier": "serve", "source": "api"})
    assert r.status_code in (200, 201), r.text
    return r.json()


def _jobs(client):
    return [(j["op"], j["artifact"], j["tier"], j["source_tier"], j["state"])
            for j in reversed(client.get("/api/jobs").json()["jobs"])]


def _copies(client, alias):
    a = next(x for x in client.get("/api/catalog/artifacts").json() if x["label"] == alias)
    return {c["tier"]: c["state"] for c in a["copies"]}


def test_the_promotion_job_reads_the_hottest_ready_copy(env):
    client, worker = env
    _add("m", ("fast", "slow", "cold"))
    _promote(client, "m")
    worker.tick()
    assert _jobs(client) == [("copy", "m", "serve", "fast", "done")]
    assert _copies(client, "m")["serve"] == "verified"


def test_the_promotion_job_reads_the_colder_ready_copy_when_only_it_has_one(env):
    client, worker = env
    _add("m", ("slow", "cold"))
    _promote(client, "m")
    worker.tick()
    assert _jobs(client) == [("copy", "m", "serve", "slow", "done")]


def test_the_promotion_job_passes_over_a_ready_tier_no_agent_copies_from(env):
    # `fast` is worked only by a host agent that maps `fast` alone, so no agent reads it
    # and writes `serve`. The job reads `slow` and runs, instead of waiting for ever.
    client, worker = env
    with new_session() as session:
        agent = Agent(name="ai-01", token_sha256="0" * 64, last_hello=utcnow(),
                      tiers={"fast": {"present": True, "reached": True}})
        session.add(agent)
        session.flush()
        fast = session.scalars(select(Tier).where(Tier.name == "fast")).one()
        fast.agent_id, fast.local_agent = agent.id, False
        session.commit()
    _add("m", ("fast", "slow", "cold"))
    _promote(client, "m")
    worker.tick()
    assert _jobs(client) == [("copy", "m", "serve", "slow", "done")]
    assert _copies(client, "m")["serve"] == "verified"


def test_the_take_off_job_lands_on_the_ready_tier_an_agent_copies_to(env):
    # Issue 90: `fast` is written only by a host agent that maps `fast` alone, so no agent
    # reads `serve` and writes `fast`. The idle model leaves `serve` by an ordinary copy to
    # `slow`, which the local agent runs, instead of a download proposed to `fast`.
    client, worker = env
    with new_session() as session:
        agent = Agent(name="ai-01", token_sha256="0" * 64, last_hello=utcnow(),
                      tiers={"fast": {"present": True, "reached": True}})
        session.add(agent)
        session.flush()
        fast = session.scalars(select(Tier).where(Tier.name == "fast")).one()
        fast.agent_id, fast.local_agent = agent.id, False
        session.commit()
    _add("m", ("serve",))
    with new_session() as session:   # unused for long enough to be taken off
        a = session.scalars(select(Artifact)).one()
        a.copies[0].verified_at = utcnow() - dt.timedelta(days=60)
        session.commit()
    with new_session() as session:   # the routes the policy is given
        routes, no_copy = copy_routing(session)
    assert ("serve", "slow") in routes and ("serve", "fast") not in routes
    assert ("serve", "fast") in no_copy
    body = client.get("/api/automation").json()["settings"] | {"idle": "auto"}
    assert client.put("/api/automation", json=body).status_code == 200
    worker.tick()
    assert _jobs(client)[0] == ("copy", "m", "slow", "serve", "done")
    assert all(j[0] != "download" for j in _jobs(client))
    assert _copies(client, "m")["slow"] == "verified"
