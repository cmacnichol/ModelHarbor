"""Download from the source in place of a copy no agent can make (issue 33; docs/tiering.md,
"Copy routing"). Only ever proposed: nothing but the user's approval of the job runs it.

The pure engine first, then through the HTTP API with the worker: the serving tier `ssd`
has a host agent that maps only `ssd` (it never runs here), and the local agent works
`flash` and `archive`, so no configured agent reads `ssd` and writes a colder tier."""

from __future__ import annotations

import datetime as dt
import hashlib

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from front_door import FrontDoor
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
from modelharbor.tiers.automation import Automation
from modelharbor.tiers.policy import (
    REDOWNLOAD,
    ArtifactView,
    Move,
    TierSpec,
    Trigger,
    evaluate,
)

GB = 1_000_000_000
NOW = dt.datetime(2026, 12, 12, tzinfo=dt.UTC)
OLD = NOW - dt.timedelta(days=60)
TIERS = [
    TierSpec("mac-ssd", 1, 100 * GB, 0.90, 0.75, "serving"),
    TierSpec("nas-flash", 2, 800 * GB, 0.90, 0.80),
    TierSpec("nas-archive", 3, None, role="archive"),
]
WHY = "no agent reads mac-ssd and writes nas-flash: map the serving tier mac-ssd"
NO_COPY = {("mac-ssd", "nas-flash"): WHY,
           ("mac-ssd", "nas-archive"): "no agent reads mac-ssd and writes nas-archive"}
ON_SSD = {"mac-ssd": "verified"}


def art(alias, gb=10, policy="cached", copies=None, **kw):
    return ArtifactView(alias, int(gb * GB), policy, dict(copies or ON_SSD), **kw)


def ops(p):
    return [(a.op, a.alias, a.tier, a.rule) for a in p.actions]


def blocked(p):
    return {(b.op, b.alias, b.tier): b.reason for b in p.blocked}


def run(arts, trigger, no_copy=NO_COPY):
    return evaluate(TIERS, arts, trigger, NOW, no_copy=no_copy)


AUTO_ALL = Trigger("automation", rules=frozenset({"idle", "pressure", "archive", "demand"}))


# ------------------------------------------------------------------ pure engine
def test_idle_proposes_a_download_to_the_ready_tier_in_place_of_the_copy():
    p = run([art("old", last_used=OLD)], Trigger("idle"))
    assert ops(p) == [("download", "old", "nas-flash", REDOWNLOAD)]
    action = p.actions[0]
    assert action.source_tier is None
    assert action.reason == ("download from the source in place of a copy (to take it off "
                             f"mac-ssd: unused for 60 days): {WHY}")
    assert ("remove", "old", "mac-ssd") not in blocked(p)  # it is leaving, by download


def test_without_the_routing_input_the_copy_is_planned_as_before():
    p = evaluate(TIERS, [art("old", last_used=OLD)], Trigger("idle"), NOW)
    assert [(a.op, a.source_tier) for a in p.actions] == [("copy", "mac-ssd")]


def test_pressure_counts_the_download_as_leaving():
    arts = [art("a", 50, last_used=OLD), art("b", 45, last_used=NOW)]
    p = run(arts, Trigger("watermark"))
    assert ops(p) == [("download", "a", "nas-flash", REDOWNLOAD)]
    assert "stays above" not in " ".join(p.warnings)


def test_assigned_colder_proposes_a_download_and_keeps_the_serving_copy():
    p = run([art("m", policy="nas-only", home="nas-flash")], Trigger("assignment"))
    assert ops(p) == [("download", "m", "nas-flash", REDOWNLOAD)]
    assert "assigned to nas-flash" in p.actions[0].reason


def test_retiring_proposes_a_download_to_the_archive():
    p = run([art("m", policy="archived")], Trigger("assignment"))
    assert ops(p) == [("download", "m", "nas-archive", REDOWNLOAD)]


def test_the_archive_rule_proposes_a_download_when_the_only_copy_cannot_be_copied():
    p = run([art("m", in_use=True)], AUTO_ALL)
    assert ops(p) == [("download", "m", "nas-archive", REDOWNLOAD)]
    assert p.actions[0].reason.endswith("no agent reads mac-ssd and writes nas-archive")


def test_the_archive_copy_a_download_click_approved_becomes_a_proposal_too():
    p = run([art("m", archive_approved=True, in_use=True)], Trigger("assignment"))
    assert ops(p) == [("download", "m", "nas-archive", REDOWNLOAD)]


def test_an_approved_move_request_colder_becomes_a_proposal():
    trig = Trigger("automation", moves=(Move("m", "nas-flash", remove_hotter=True,
                                             asked_by="mcp"),))
    p = run([art("m", in_use=True)], trig)
    assert ops(p) == [("download", "m", "nas-flash", REDOWNLOAD)]


def test_a_local_artifact_waits_with_the_reason():
    p = run([art("mine", local=True, last_used=OLD)], Trigger("idle"))
    assert ops(p) == []
    assert blocked(p)[("copy", "mine", "nas-flash")] == (
        f"waiting: {WHY}; a local artifact has no source to download it from again")


def test_a_protected_local_artifact_waits_for_the_archive_too():
    p = run([art("mine", local=True, protected=True)], AUTO_ALL)
    assert ops(p) == []
    assert blocked(p)[("copy", "mine", "nas-archive")].endswith(
        "a local artifact has no source to download it from again")


def test_a_lock_without_every_sha256_waits():
    p = run([art("m", last_used=OLD, lock_complete=False)], Trigger("idle"))
    assert ops(p) == []
    assert "lacks a commit or a file's sha256" in blocked(p)[("copy", "m", "nas-flash")]


def test_another_source_that_an_agent_copies_from_is_used_instead():
    copies = {"mac-ssd": "verified", "nas-flash": "verified"}
    no_copy = {("nas-flash", "nas-archive"): "no agent reads nas-flash and writes nas-archive"}
    p = run([art("m", copies=copies, in_use=True)], AUTO_ALL, no_copy)
    assert [(a.op, a.tier, a.source_tier) for a in p.actions] == [
        ("copy", "nas-archive", "mac-ssd")]


def test_a_copy_to_a_hotter_tier_is_never_replaced_by_a_download():
    no_copy = {("nas-archive", "nas-flash"): "no agent reads nas-archive and writes nas-flash"}
    p = run([art("m", policy="nas-only", home="nas-flash", copies={"nas-archive": "verified"})],
            Trigger("assignment"), no_copy)
    assert [(a.op, a.source_tier) for a in p.actions] == [("copy", "nas-archive")]


def test_the_download_needs_room_on_the_destination():
    tiers = [TIERS[0], TierSpec("nas-flash", 2, 10 * GB, 0.90, 0.80), TIERS[2]]
    p = evaluate(tiers, [art("big", 50, last_used=OLD)], Trigger("idle"), NOW, no_copy=NO_COPY)
    assert ops(p) == []
    assert "no room on a ready tier" in blocked(p)[("remove", "big", "mac-ssd")]


def test_a_removed_artifact_is_never_downloaded():
    p = run([art("gone", removed=True, last_used=OLD)], AUTO_ALL)
    assert all(a.op == "remove" for a in p.actions)


def test_a_superseded_artifact_is_not_downloaded_again():
    old = art("m@aaaaaaaa", superseded=True, policy="archived")
    p = run([old], Trigger("automation", moves=(Move("m@aaaaaaaa", "nas-archive"),)))
    assert ops(p) == []
    assert "superseded" in blocked(p)[("copy", "m@aaaaaaaa", "nas-archive")]
    # Its own assignment to the archive tier does not even ask for it (issue 331).
    p = run([old], Trigger("assignment"))
    assert ops(p) == [] and ("copy", "m@aaaaaaaa", "nas-archive") not in blocked(p)


@pytest.mark.parametrize("mode", ["off", "propose", "auto"])
def test_no_rule_mode_or_approval_queues_a_download_in_place_of_a_copy(mode):
    settings = Automation(demand=mode, idle=mode, pressure=mode, archive=mode)
    assert settings.decide(REDOWNLOAD) == "propose"


# ------------------------------------------------------------------ through the API
def _data(alias: str, size: int = 2048) -> bytes:
    return (alias.encode() * (size // len(alias) + 1))[:size]


@pytest.fixture
def env(tmp_path):
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=0.00001)
               for i, (n, r) in enumerate(
                   (("ssd", "serving"), ("flash", "ready"), ("archive", "archive")), start=1)],
    )
    s.llm.enabled = False
    for t in s.tiers:
        t.local_agent = t.name != "ssd"
    client = TestClient(create_app(s))
    with new_session() as session:  # the inference host's agent: it maps only ssd
        agent = Agent(name="ai-01", token_sha256="0" * 64, last_hello=utcnow(),
                      tiers={"ssd": {"present": True, "reached": True}})
        session.add(agent)
        session.flush()
        session.scalars(select(Tier).where(Tier.name == "ssd")).one().agent_id = agent.id
        session.commit()
    _set(client, archive="off")
    fetched: list[tuple[str, str, str]] = []

    def fetch(repo, revision, path, directory, progress):
        fetched.append((repo, revision, path))
        data = _data(repo.split("/")[1])
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_bytes(data)
        progress(len(data))

    return client, Worker(s, fetch=fetch), fetched


def _set(client, **changes):
    body = client.get("/api/automation").json()["settings"] | changes
    r = client.put("/api/automation", json=body)
    assert r.status_code == 200, r.text


def _add(alias: str, on: tuple[str, ...] = ("ssd",), source: str = "huggingface") -> int:
    data = _data(alias)
    with new_session() as session:
        art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision="a" * 40,
                       total_bytes=len(data), source=source)
        art.files.append(ArtifactFile(path="model.safetensors", size=len(data),
                                      sha256=hashlib.sha256(data).hexdigest()))
        for name in on:
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            target = copy_dir(tier, art) / "model.safetensors"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            session.add(Copy(artifact=art, tier=tier, path=str(copy_dir(tier, art)),
                             state=CopyState.verified, verified_at=utcnow() - dt.timedelta(
                                 days=60)))
        session.commit()
        return art.id


def _jobs(client):
    return [(j["op"], j["artifact"], j["tier"], j["rule"], j["state"])
            for j in reversed(client.get("/api/jobs").json()["jobs"])]


def _copies(client, alias):
    art = next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)
    return {c["tier"]: c["state"] for c in art["copies"]}


def _proposed(client) -> int:
    return next(j["id"] for j in client.get("/api/jobs").json()["jobs"]
                if j["state"] == "proposed")


def _tier_id(client, name):
    return next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == name)


def _local_on_ssd(client):
    r = client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}", json={"local_agent": True})
    assert r.status_code == 200, r.text


def test_an_idle_model_set_to_automatic_still_waits_for_the_user(env):
    client, worker, fetched = env
    _set(client, idle="auto")
    _add("old")
    worker.tick()
    worker.tick()  # proposed once, never run on its own
    assert _jobs(client) == [("download", "old", "flash", REDOWNLOAD, "proposed")]
    assert fetched == []
    job = client.get("/api/jobs").json()["jobs"][0]
    assert job["reason"].startswith("download from the source in place of a copy")
    assert "no agent reads ssd and writes flash" in job["reason"]

    assert client.post(f"/api/jobs/{job['id']}/approve").status_code == 200
    worker.tick()
    assert fetched == [("org/old", "a" * 40, "model.safetensors")]  # the locked commit
    assert _copies(client, "old") == {"ssd": "verified", "flash": "verified"}
    # Verified: idle (automatic) now removes the serving copy, which waits for ssd's agent.
    worker.tick()
    assert _jobs(client)[-1] == ("remove", "old", "ssd", "idle", "queued")
    _local_on_ssd(client)
    worker.tick()
    assert _copies(client, "old") == {"flash": "verified"}


def test_an_assignment_does_not_approve_it(env):
    client, worker, fetched = env
    art = _add("m")
    r = client.patch(f"/api/catalog/artifacts/{art}",
                     json={"assigned_tier_id": _tier_id(client, "flash")})
    assert r.status_code == 200
    worker.tick()
    assert _jobs(client) == [("download", "m", "flash", REDOWNLOAD, "proposed")]
    assert fetched == []
    client.post(f"/api/jobs/{_proposed(client)}/approve")
    worker.tick()
    worker.tick()
    # The assignment's removal of the serving copy follows at once (it approved that).
    assert _jobs(client)[-1] == ("remove", "m", "ssd", "policy", "queued")


def test_retiring_does_not_approve_it(env):
    client, worker, fetched = env
    art = _add("m")
    client.patch(f"/api/catalog/artifacts/{art}",
                 json={"assigned_tier_id": _tier_id(client, "archive")})
    worker.tick()
    assert _jobs(client) == [("download", "m", "archive", REDOWNLOAD, "proposed")]
    assert fetched == []


def test_the_archive_rule_set_to_automatic_does_not_approve_it(env, monkeypatch):
    client, worker, fetched = env
    _set(client, archive="auto")
    _add("m")
    # In use, so idle and pressure leave it on ssd.
    FrontDoor(monkeypatch, worker).report(("w", "m", None))
    worker.tick()
    assert _jobs(client) == [("download", "m", "archive", REDOWNLOAD, "proposed")]
    archive = next(a for a in client.get("/api/catalog/artifacts").json())["archive"]
    assert archive["state"] == "not archived yet"
    assert archive["detail"].startswith("download from the source proposed in place of a copy")
    assert fetched == []


@pytest.mark.parametrize("source", ["api", "mcp", "ui"])
def test_a_move_request_does_not_approve_it(env, source):
    client, worker, fetched = env
    _set(client, idle="off", requests={"ui": "auto", "api": "auto", "agent": "auto",
                                       "mcp": "auto"})
    _add("m")
    r = client.post("/api/moves", json={"artifact": "m", "tier": "flash", "source": source})
    assert r.status_code in (200, 201), r.text
    worker.tick()
    assert _jobs(client) == [("download", "m", "flash", REDOWNLOAD, "proposed")]
    assert fetched == []


def test_a_dismissed_proposal_is_not_raised_again(env):
    client, worker, _ = env
    _add("old")
    worker.tick()
    assert client.post(f"/api/jobs/{_proposed(client)}/cancel").status_code == 200
    worker.tick()
    worker.tick()
    assert _jobs(client) == [("download", "old", "flash", REDOWNLOAD, "cancelled")]
    assert _copies(client, "old") == {"ssd": "verified"}


def test_no_proposal_when_a_copy_can_run(env):
    client, worker, _ = env
    _local_on_ssd(client)
    _add("old")
    worker.tick()
    assert _jobs(client) == [("copy", "old", "flash", "idle", "proposed")]


def test_lost_route_keeps_copy_approval_separate_from_a_download(env):
    client, worker, fetched = env
    _local_on_ssd(client)
    _set(client, idle="off", archive="propose")
    _add("old")
    worker.tick()
    copy_id = _proposed(client)
    client.post(f"/api/jobs/{copy_id}/approve").raise_for_status()
    client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}",
                 json={"local_agent": False}).raise_for_status()
    worker.tick()
    assert _jobs(client) == [("copy", "old", "archive", "archive", "queued"),
                             ("download", "old", "archive", REDOWNLOAD, "proposed")]
    assert fetched == []

    _local_on_ssd(client)
    worker.tick()
    assert _jobs(client) == [("copy", "old", "archive", "archive", "done"),
                             ("download", "old", "archive", REDOWNLOAD, "cancelled")]
    assert fetched == []


def test_a_proposal_is_withdrawn_once_an_agent_can_copy(env):
    client, worker, _ = env
    _add("old")
    worker.tick()
    _local_on_ssd(client)
    worker.tick()
    assert _jobs(client) == [("download", "old", "flash", REDOWNLOAD, "cancelled"),
                             ("copy", "old", "flash", "idle", "proposed")]


def test_a_local_artifact_waits_and_says_it_has_no_source(env):
    client, worker, _ = env
    _add("mine", source="local")
    worker.tick()
    out = client.get("/api/jobs").json()
    assert out["jobs"] == []
    reason = next(w["reason"] for w in out["waiting"] if w["artifact"] == "mine")
    assert reason.startswith("waiting: no agent reads ssd and writes flash")
    assert reason.endswith("a local artifact has no source to download it from again")


def test_a_held_model_downloads_its_own_locked_commit(env):
    client, worker, fetched = env
    art = _add("m")
    assert client.patch(f"/api/catalog/artifacts/{art}", json={"held": True}).status_code == 200
    worker.tick()
    assert client.post(f"/api/jobs/{_proposed(client)}/approve").status_code == 200
    worker.tick()
    assert fetched == [("org/m", "a" * 40, "model.safetensors")]
    assert _copies(client, "m")["flash"] == "verified"


def test_a_removed_model_proposes_nothing_and_its_proposal_cannot_be_approved(env):
    client, worker, _ = env
    art = _add("m")
    worker.tick()
    job = _proposed(client)
    r = client.post(f"/api/catalog/artifacts/{art}/remove", json={"confirm": "m"})
    assert r.status_code == 200, r.text
    worker.tick()
    assert client.post(f"/api/jobs/{job}/approve").status_code == 409
    assert ("download", "m", "flash", REDOWNLOAD, "cancelled") in _jobs(client)
    assert not any(j[0] == "download" and j[4] == "proposed" for j in _jobs(client))


def test_a_configured_agent_that_has_not_said_hello_is_given_the_benefit_of_the_doubt(env):
    client, worker, _ = env
    with new_session() as session:
        agent = session.scalars(select(Agent)).one()
        agent.last_hello, agent.tiers = None, None
        session.commit()
    _add("old")
    worker.tick()
    assert _jobs(client) == [("copy", "old", "flash", "idle", "proposed")]


def test_evaluate_shows_the_download_in_place_of_the_copy_and_changes_nothing(env):
    client, worker, fetched = env
    _add("old")
    r = client.post("/api/tiers/evaluate", json={"kind": "idle"})
    assert r.status_code == 200, r.text
    actions = [(a["op"], a["alias"], a["rule"]) for a in r.json()["actions"]]
    assert ("download", "old", REDOWNLOAD) in actions
    assert ("copy", "old", "idle") not in actions
    assert _jobs(client) == [] and fetched == []
